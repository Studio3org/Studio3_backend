"""Auth: request/response, validation; calls services and DAOs; returns (data, status, cookie_ops)."""
import os
import uuid
import secrets
import hashlib
import hmac
import bcrypt
from datetime import datetime, timezone, timedelta
from flask import request, g
from redis.exceptions import RedisError
from sqlalchemy.exc import IntegrityError

from src.shared.config.database import SessionLocal
from src.shared.constants import CURRENT_PRIVACY_VERSION, CURRENT_TERMS_VERSION
from src.shared.moderation.text_filter import ensure_clean
from src.shared.utils.app_error import AppError
from src.shared.utils.messages import (
    OTP_SENT,
    OTP_VERIFICATION_FAILED,
    EMAIL_REQUIRED,
    LOGIN_IDENTIFIER_REQUIRED,
    USERNAME_REQUIRED,
    NAME_REQUIRED,
    PASSWORD_REQUIRED,
    INVALID_CREDENTIALS,
    USER_ALREADY_EXISTS,
    LOGOUT_SUCCESS,
    LOGOUT_ALL_SUCCESS,
    INVALID_RESET_TOKEN,
    UNAUTHORIZED,
)
from src.shared.utils.jwt_utils import sign_access_token
from src.shared.utils.rate_limit import rate_limit_ip
from src.shared.username.constants import RATE_CHECK_PER_IP, RATE_REGISTER_PER_IP
from src.shared.username.normalize import normalize
from src.shared.username.availability import check_availability, invalidate_username_cache
from src.shared.notification.email_service import send_account_email as send_email  # account emails reach hidden accounts too
from src.shared.templates.otp_template import get_otp_html
from src.modules.auth.auth_dao import (
    find_user_by_email,
    find_user_by_username_or_history,
    create_user,
)
from src.modules.auth.services import login_lock
from src.modules.auth.services.otp_service import (
    acquire_lock,
    check_resend_limit,
    store_otp,
    verify_otp,
    verify_otp_limited,
    peek_otp,
    generate_otp,
)
from src.modules.auth.services.password_reset_service import (
    issue_reset_grant,
    request_password_reset,
    reset_password as do_reset_password,
)
from src.modules.sessions.session_service import (
    create_session,
    delete_session,
    delete_all_sessions_for_user,
)
from src.modules.sessions.refresh_token_dao import (
    create as create_refresh_token,
    find_by_id,
    revoke_by_id,
    revoke_all_for_user,
)
from src.modules.user.user_serializers import auth_user_dict, user_to_dict
from src.shared.config.cors import refresh_cookie_flags

SALT_ROUNDS = int(os.getenv("SALT_ROUNDS", "10"))
# Sessions/refresh tokens never expire on their own — only explicit logout
# (or logout-all-devices) ends one. Cookies and the DB's `expires_at`
# column need *some* concrete value, so a far-future date stands in for
# "never" rather than a real expiry.
REFRESH_TOKEN_DAYS = 365 * 100
COOKIE_MAX_AGE = REFRESH_TOKEN_DAYS * 24 * 3600
MIN_PASSWORD_LEN = 8

# Sign-in by email (BACKEND_CHANGES B30): what a code is for. `signup` is the code that
# precedes creating an account (and what an older app sends without a purpose); `login` signs
# an existing account in; `reset` buys a short grant to set a new password.
PURPOSE_SIGNUP = "signup"
PURPOSE_LOGIN = "login"
PURPOSE_RESET = "reset"
PURPOSES = (PURPOSE_SIGNUP, PURPOSE_LOGIN, PURPOSE_RESET)

# The email check answers whether an address has an account, so it is held to a few asks a
# minute from one address.
RATE_EMAIL_CHECK_PER_IP = 10
# Login and reset codes: guesses from one address a minute, on top of the per-code limit.
RATE_CODE_VERIFY_PER_IP = 20
# Password attempts from one address a minute. The per-account lock (login_lock) stops one
# account being guessed; this stops one address trying a password across many accounts.
RATE_LOGIN_PER_IP = 20


def _purpose(body: dict) -> str:
    purpose = (body.get("purpose") or PURPOSE_SIGNUP).strip().lower()
    if purpose not in PURPOSES:
        raise AppError("Unknown code purpose.", 400)
    return purpose


def _otp_key(purpose: str, email: str) -> str:
    """Each purpose keeps its own code, so a sign-up code can't be spent as a login."""
    return email if purpose == PURPOSE_SIGNUP else f"{purpose}:{email}"


def _live_account(db, email: str):
    user = find_user_by_email(db, email)
    return None if user is None or user.deleted_at else user


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=SALT_ROUNDS)).decode()


def _verify_password(password: str, pwd_hash: str) -> bool:
    return bcrypt.checkpw(password.encode(), pwd_hash.encode())


_REFRESH_HASH_PREFIX = "sha256$"


def _hash_refresh_secret(secret: str) -> str:
    """A refresh secret is 32 random bytes, not something a person chose, so a fast hash is
    as safe as a slow one: there is nothing to guess. bcrypt cost ~60 ms of CPU twice per
    refresh (check, then hash the next), stalling every other request on the gevent worker
    meanwhile. Tokens hashed with bcrypt before still check (`_refresh_secret_matches`)."""
    return _REFRESH_HASH_PREFIX + hashlib.sha256(secret.encode()).hexdigest()


def _refresh_secret_matches(secret: str, hashed: str) -> bool:
    if hashed.startswith(_REFRESH_HASH_PREFIX):
        return hmac.compare_digest(_hash_refresh_secret(secret), hashed)
    # Issued before the switch: bcrypt.
    try:
        return bcrypt.checkpw(secret.encode(), hashed.encode())
    except ValueError:
        return False


def _issue_session_and_tokens(user, request_obj=None):
    db = SessionLocal()
    try:
        user_id = str(user.id)
        user_agent = request_obj.headers.get("User-Agent", "") if request_obj else ""
        ip = request_obj.remote_addr if request_obj else ""
        session_id = create_session(user_id, user_agent, ip)
        access_token = sign_access_token({"sub": user_id, "sessionId": session_id})

        secret = secrets.token_hex(32)
        hashed = _hash_refresh_secret(secret)
        expires_at = datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_DAYS)
        row = create_refresh_token(db, user.id, hashed, session_id, expires_at)
        cookie_value = f"{row.id}.{secret}"

        cookie_opts = {
            "value": cookie_value,
            "max_age": COOKIE_MAX_AGE,
            **refresh_cookie_flags(request_obj),
        }

        return (
            {"accessToken": access_token, "user": user_to_dict(db, user)},
            200,
            {"set_refresh_cookie": cookie_opts},
        )
    finally:
        db.close()


def username_check():
    rate_limit_ip("username_check", RATE_CHECK_PER_IP, 60)
    raw = (request.args.get("username") or "").strip()
    for_user_id = None
    if request.args.get("for_user_id") == "me" and hasattr(g, "user") and g.user:
        for_user_id = uuid.UUID(g.user["id"])

    db = SessionLocal()
    try:
        result = check_availability(db, raw, exclude_user_id=for_user_id, include_suggestions=True)
        return {
            "available": result.available,
            "normalized": result.normalized,
            "reason": result.reason,
            "message": result.message,
            "suggestions": result.suggestions,
        }, 200, None
    finally:
        db.close()


def email_check():
    """`POST /api/auth/email/check {email}` → `{exists}` (B30): the first screen sends a new
    email to the code and profile steps and a known one to Welcome back. Rate limited per
    address; a deleted account doesn't count."""
    rate_limit_ip("email_check", RATE_EMAIL_CHECK_PER_IP, 60)
    body = request.get_json() or {}
    email = (body.get("email") or "").strip().lower()
    if not email or "@" not in email:
        raise AppError(EMAIL_REQUIRED, 400)
    db = SessionLocal()
    try:
        return {"exists": _live_account(db, email) is not None}, 200, None
    finally:
        db.close()


_CODE_SUBJECTS = {
    PURPOSE_SIGNUP: "Your verification code",
    PURPOSE_LOGIN: "Your login code",
    PURPOSE_RESET: "Your password reset code",
}


def otp_generate():
    body = request.get_json() or {}
    email = (body.get("email") or "").strip().lower()
    if not email:
        raise AppError(EMAIL_REQUIRED, 400)
    purpose = _purpose(body)
    key = _otp_key(purpose, email)
    if not acquire_lock(key):
        raise AppError("Please wait before requesting another code.", 429)
    if not check_resend_limit(key):
        raise AppError("Resend limit exceeded. Try again later.", 429)
    if purpose != PURPOSE_SIGNUP:
        # A login or reset code only goes to an account; the answer is the same either way.
        db = SessionLocal()
        try:
            if _live_account(db, email) is None:
                return {"message": OTP_SENT}, 200, None
        finally:
            db.close()
    otp = generate_otp(6)
    store_otp(key, otp)
    if not send_email(email, _CODE_SUBJECTS[purpose], get_otp_html(otp)):
        raise AppError("Could not send the verification email. Please try again.", 502)
    return {"message": OTP_SENT}, 200, None


def otp_resend():
    return otp_generate()


def otp_verify():
    """The code screen.

    `purpose: "signup"` (or none): check-only — does not consume the code or create an
    account; the real, single-use check still happens in register() via verify_otp().

    `purpose: "login"` (B30): spends the code and signs the account in, as `/login` does; it
    also lifts a lock from wrong passwords. `purpose: "reset"`: spends the code and returns
    `{"resetToken"}`, which `/reset-password` takes for ten minutes, once. Login and reset
    codes die after five wrong guesses."""
    body = request.get_json() or {}
    email = (body.get("email") or "").strip().lower()
    otp = (body.get("otp") or "").strip()
    if not email:
        raise AppError(EMAIL_REQUIRED, 400)
    purpose = _purpose(body)
    rate_limit_ip("otp_verify", RATE_CODE_VERIFY_PER_IP, 60, fail_closed=True)
    if purpose == PURPOSE_SIGNUP:
        if not otp or not peek_otp(email, otp):
            raise AppError(OTP_VERIFICATION_FAILED, 400)
        return {"verified": True}, 200, None

    if not otp or not verify_otp_limited(_otp_key(purpose, email), otp):
        raise AppError(OTP_VERIFICATION_FAILED, 400)
    db = SessionLocal()
    try:
        user = _live_account(db, email)
        if user is None:
            raise AppError(OTP_VERIFICATION_FAILED, 400)
        if purpose == PURPOSE_RESET:
            return {"resetToken": issue_reset_grant(db, user)}, 200, None
        login_lock.clear(user.id)
        if _accepted_terms(body):
            _record_terms_acceptance(db, user)
        return _sign_in(db, user)
    finally:
        db.close()


def _accepted_terms(body: dict) -> bool:
    return body.get("acceptedTerms") is True


def _record_terms_acceptance(db, user) -> None:
    user.terms_accepted_at = datetime.now(timezone.utc)
    user.terms_version = CURRENT_TERMS_VERSION
    user.privacy_version = CURRENT_PRIVACY_VERSION
    db.commit()
    db.refresh(user)


def register():
    rate_limit_ip("register", RATE_REGISTER_PER_IP, 60, fail_closed=True)
    body = request.get_json() or {}
    username_raw = (body.get("username") or "").strip()
    name = (body.get("name") or "").strip()
    email = (body.get("email") or "").strip().lower()
    password = body.get("password")
    otp = (body.get("otp") or "").strip()
    phone = (body.get("phone") or "").strip() or None

    if not username_raw:
        raise AppError(USERNAME_REQUIRED, 400)
    if not name:
        raise AppError(NAME_REQUIRED, 400)
    ensure_clean(name, "name")
    if not email:
        raise AppError(EMAIL_REQUIRED, 400)
    if not password or len(password) < MIN_PASSWORD_LEN:
        raise AppError(PASSWORD_REQUIRED if not password else "Password must be at least 8 characters.", 400)
    # Older app builds don't send the flag at all, so only an explicit refusal is rejected;
    # every current client blocks the Create button until the terms checkbox is ticked.
    if body.get("acceptedTerms") is False:
        raise AppError("You must agree to the Terms of Use to create an account.", 400)
    if not otp:
        raise AppError(OTP_VERIFICATION_FAILED, 400)
    if not verify_otp(email, otp):
        raise AppError(OTP_VERIFICATION_FAILED, 400)

    norm = normalize(username_raw)
    if not norm.ok or not norm.normalized:
        raise AppError("Invalid username format.", 400)

    db = SessionLocal()
    try:
        if find_user_by_email(db, email):
            raise AppError(USER_ALREADY_EXISTS, 409)

        avail = check_availability(db, norm.normalized, include_suggestions=True)
        if not avail.available:
            msg = avail.message
            if avail.suggestions:
                msg += f" Try: {', '.join(avail.suggestions[:3])}"
            raise AppError(msg, 409)

        try:
            user = create_user(
                db,
                username=norm.normalized,
                email=email,
                name=name,
                password_hash=_hash_password(password),
                email_verified=True,
                phone=phone,
            )
        except IntegrityError:
            db.rollback()
            raise AppError("Username or email was just taken. Try another.", 409)

        if _accepted_terms(body):
            _record_terms_acceptance(db, user)
        invalidate_username_cache(norm.normalized)
        return _issue_session_and_tokens(user, request)
    finally:
        db.close()


def login():
    rate_limit_ip("login", RATE_LOGIN_PER_IP, 60, fail_closed=True)
    body = request.get_json() or {}
    identifier_raw = (body.get("username") or "").strip()
    password = body.get("password")
    if not identifier_raw:
        raise AppError(LOGIN_IDENTIFIER_REQUIRED, 400)
    if not password:
        raise AppError(PASSWORD_REQUIRED, 400)

    db = SessionLocal()
    try:
        if "@" in identifier_raw:
            user = find_user_by_email(db, identifier_raw.lower())
        else:
            norm = normalize(identifier_raw)
            if not norm.ok or not norm.normalized:
                raise AppError(INVALID_CREDENTIALS, 401)
            user, _ = find_user_by_username_or_history(db, norm.normalized, include_hidden=True)

        if not user or not user.password or user.deleted_at:
            raise AppError(INVALID_CREDENTIALS, 401)
        # Five wrong passwords lock password log-in for 15 minutes, even with the right one;
        # the emailed login code still works (B30).
        if login_lock.is_locked(user.id):
            raise AppError(login_lock.LOCKED_MESSAGE, 429)
        if not _verify_password(password, user.password):
            if login_lock.record_failure(user.id):
                raise AppError(login_lock.LOCKED_MESSAGE, 429)
            raise AppError(INVALID_CREDENTIALS, 401)
        login_lock.clear(user.id)
        if _accepted_terms(body):
            _record_terms_acceptance(db, user)
        return _sign_in(db, user)
    finally:
        db.close()


def _sign_in(db, user):
    """Issue a session, unless the account is hidden (18 Dec 2026).

    Deactivated: logging in is coming back, so the account is restored first.
    Waiting to be deleted: nobody is signed in yet. The answer is a 403 carrying a
    single-use restoreToken for the Keep account screen (POST /api/auth/restore-account);
    Log out there simply drops it, and the date stands."""
    from src.modules.user import account_hiding, account_lifecycle

    restored = None
    if getattr(user, "hidden_at", None) is not None:
        if user.account_state == account_hiding.DELETION_SCHEDULED:
            when = account_lifecycle._date(user.deletion_scheduled_for)
            raise AppError(
                f"Your account will be deleted on {when}. Keep it to log in.",
                403,
                data={
                    **account_lifecycle.state_dict(user),
                    "restoreToken": account_lifecycle.issue_restore_grant(user),
                },
            )
        restored = account_lifecycle.restore(db, user).get("restoredFrom")
    data, status, cookie_ops = _issue_session_and_tokens(user, request)
    if restored:
        data["accountRestored"] = restored
    return data, status, cookie_ops


def restore_account():
    """Keep account: cancel the deletion, restore everything, and sign in."""
    from src.modules.user import account_lifecycle
    from src.shared.models.user import User

    body = request.get_json() or {}
    rate_limit_ip("otp_verify", RATE_CODE_VERIFY_PER_IP, 60, fail_closed=True)
    user_id = account_lifecycle.spend_restore_grant((body.get("restoreToken") or "").strip())
    if user_id is None:
        raise AppError("This link has expired. Log in again to keep your account.", 400)
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if user is None or user.deleted_at is not None:
            raise AppError("This account has already been deleted.", 410)
        restored = account_lifecycle.restore(db, user).get("restoredFrom")
        data, status, cookie_ops = _issue_session_and_tokens(user, request)
        data["accountRestored"] = restored or "active"
        return data, status, cookie_ops
    finally:
        db.close()


def refresh():
    cookie = request.cookies.get("refreshToken")
    if not cookie or "." not in cookie:
        raise AppError(UNAUTHORIZED, 401)
    parts = cookie.split(".", 1)
    token_id_str, secret = parts[0], parts[1]
    try:
        token_id = uuid.UUID(token_id_str)
    except ValueError:
        raise AppError(UNAUTHORIZED, 401)
    db = SessionLocal()
    try:
        row = find_by_id(db, token_id)
        if not row or row.is_revoked or row.expires_at < datetime.now(timezone.utc):
            raise AppError(UNAUTHORIZED, 401)
        if not _refresh_secret_matches(secret, row.hashed_token):
            raise AppError(UNAUTHORIZED, 401)
        from src.modules.sessions.session_service import find_session as _find_session
        try:
            session_found = _find_session(row.session_id) is not None
        except RedisError:
            # Redis being unreachable is an infrastructure hiccup, not a
            # real logout — don't reject a refresh just because we
            # couldn't ask Redis to confirm the session still exists.
            session_found = True
        if not session_found:
            raise AppError(UNAUTHORIZED, 401)
        from src.shared.models.user import User
        user = db.get(User, row.user_id)
        if not user or user.hidden_at is not None or user.deleted_at is not None:
            raise AppError(UNAUTHORIZED, 401)
        revoke_by_id(db, token_id, commit=False)
        return _refresh_tokens(db, user, row.session_id, request)
    finally:
        db.close()


def _refresh_tokens(db, user, session_id: str, request_obj):
    """A new access token and refresh token for the same session: the device stays the one
    session it signed in as.

    Refresh used to start a new Redis session each time and never end the old one. Sessions
    have no expiry, so every signed-in phone added one key per refresh (every 15 minutes of
    use) for good, and logging out ended only the newest. "Log out of all devices" and
    password resets scan every session key, so they slowed as the keys piled up.

    It runs in the caller's transaction, which has already revoked the old token: the reply is
    built first, then one commit revokes the old token and stores the new one together. That
    is one connection and one commit instead of three; the user row is read while it is still
    loaded (a commit expires it); and a failed insert no longer leaves the device holding a
    revoked token and nothing else, which signed it out."""
    access_token = sign_access_token({"sub": str(user.id), "sessionId": session_id})
    secret = secrets.token_hex(32)
    expires_at = datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_DAYS)
    row = create_refresh_token(db, user.id, _hash_refresh_secret(secret), session_id, expires_at, commit=False)
    cookie_opts = {
        "value": f"{row.id}.{secret}",
        "max_age": COOKIE_MAX_AGE,
        **refresh_cookie_flags(request_obj),
    }
    # The session's own fields, not the whole profile (~10 queries the app ignores).
    body = {"accessToken": access_token, "user": auth_user_dict(user)}
    db.commit()
    return body, 200, {"set_refresh_cookie": cookie_opts}


def logout():
    cookie = request.cookies.get("refreshToken")
    if cookie and "." in cookie:
        parts = cookie.split(".", 1)
        try:
            token_id = uuid.UUID(parts[0])
        except ValueError:
            pass
        else:
            db = SessionLocal()
            try:
                row = find_by_id(db, token_id)
                if row:
                    revoke_by_id(db, token_id)
                    delete_session(row.session_id)
            finally:
                db.close()
    return {"message": LOGOUT_SUCCESS}, 200, {"clear_refresh_cookie": refresh_cookie_flags()}


def logout_all():
    user_id = g.user.get("id")
    if not user_id:
        raise AppError(UNAUTHORIZED, 401)
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        raise AppError(UNAUTHORIZED, 401)
    # Everything but this device (B34): the person asking stays signed in here, and every
    # other phone, tablet and browser is signed out. Its refresh cookie is left alone.
    current = g.user.get("sessionId")
    db = SessionLocal()
    try:
        revoke_all_for_user(db, uid, keep_session_id=current)
    finally:
        db.close()
    delete_all_sessions_for_user(user_id, keep_session_id=current)
    return {"message": LOGOUT_ALL_SUCCESS}, 200, None


def forget_password():
    body = request.get_json() or {}
    email = (body.get("email") or "").strip().lower()
    if not email:
        raise AppError(EMAIL_REQUIRED, 400)
    db = SessionLocal()
    try:
        request_password_reset(db, email)
    finally:
        db.close()
    return {"message": "If an account exists with this email, you will receive a password reset link."}, 200, None


def reset_password():
    """Sets a new password with the emailed link's token or the app's reset grant (B30,
    `resetToken` from a reset code; sent as `token` or `resetToken`)."""
    body = request.get_json() or {}
    token = (body.get("token") or body.get("resetToken") or "").strip()
    new_password = body.get("newPassword")
    if not token:
        raise AppError(INVALID_RESET_TOKEN, 400)
    if not new_password or len(new_password) < MIN_PASSWORD_LEN:
        raise AppError("New password must be at least 8 characters.", 400)
    db = SessionLocal()
    try:
        ok = do_reset_password(db, token, _hash_password(new_password))
    finally:
        db.close()
    if not ok:
        raise AppError(INVALID_RESET_TOKEN, 400)
    return {"message": "Password has been reset successfully."}, 200, None


def change_password():
    """Authenticated password change (distinct from the email-token forget/reset flow above).
    Invalidates other active sessions, same as logout-all, since a password change should
    kill any sessions started before the credential was known to be compromised/changed —
    but immediately reissues a fresh session/token pair for THIS device/request, so the
    user isn't also logged out of the device where they just changed their password."""
    from src.modules.auth.auth_dao import update_user_password
    from src.shared.models.user import User

    body = request.get_json() or {}
    current_password = body.get("currentPassword")
    new_password = body.get("newPassword")
    if not current_password:
        raise AppError("Current password is required.", 400)
    if not new_password or len(new_password) < MIN_PASSWORD_LEN:
        raise AppError("New password must be at least 8 characters.", 400)

    user_id = uuid.UUID(g.user["id"])
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if not user or not user.password or not _verify_password(current_password, user.password):
            raise AppError("Current password is incorrect.", 401)
        update_user_password(db, user_id, _hash_password(new_password))
        revoke_all_for_user(db, user_id)
    finally:
        db.close()

    delete_all_sessions_for_user(str(user_id))

    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        return _issue_session_and_tokens(user, request)
    finally:
        db.close()


def _leave_account(mode: str):
    """Deactivate, or delete with 30 days to come back (account_lifecycle)."""
    from src.modules.user import account_lifecycle
    from src.shared.models.user import User

    body = request.get_json() or {}
    password = body.get("password")
    if not password:
        raise AppError("Password is required.", 400)
    user_id = uuid.UUID(g.user["id"])
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if not user or not user.password or not _verify_password(password, user.password):
            raise AppError("Password is incorrect.", 401)
        state = account_lifecycle.leave(db, user, mode, body.get("reason"))
    finally:
        db.close()
    return {"deleted": mode == account_lifecycle.MODE_DELETE, **state}, 200


def delete_account():
    """Hide the account now and delete it for good on day 30, unless they log back in and
    keep it. (Before 18 Dec 2026 this erased everything on the spot.)"""
    return _leave_account("delete")


def deactivate_account():
    """Hide the account until they log back in. Once a week at most."""
    return _leave_account("deactivate")


def _email_change_otp_key(new_email: str) -> str:
    # Prefixed so it never collides with a registration OTP for the same address.
    return f"email_change:{new_email}"


def request_email_change():
    """Step 1 of authenticated email change: send an OTP to the NEW address before
    anything is written, mirroring register()'s verify-before-write pattern."""
    from src.modules.auth.auth_dao import find_user_by_email

    body = request.get_json() or {}
    new_email = (body.get("newEmail") or "").strip().lower()
    if not new_email:
        raise AppError(EMAIL_REQUIRED, 400)

    db = SessionLocal()
    try:
        if find_user_by_email(db, new_email):
            raise AppError("This email is already in use.", 409)
    finally:
        db.close()

    key = _email_change_otp_key(new_email)
    if not acquire_lock(key):
        raise AppError("Please wait before requesting another code.", 429)
    if not check_resend_limit(key):
        raise AppError("Resend limit exceeded. Try again later.", 429)
    otp = generate_otp(6)
    store_otp(key, otp)
    send_email(new_email, "Confirm your new email", get_otp_html(otp))
    return {"message": "Verification code sent to the new email address."}, 200, None


def confirm_email_change():
    """Step 2: verify the OTP sent to the new address, then swap User.email."""
    from src.modules.auth.auth_dao import find_user_by_email, update_user_email

    body = request.get_json() or {}
    new_email = (body.get("newEmail") or "").strip().lower()
    otp = (body.get("otp") or "").strip()
    if not new_email:
        raise AppError(EMAIL_REQUIRED, 400)
    rate_limit_ip("otp_verify", RATE_CODE_VERIFY_PER_IP, 60, fail_closed=True)
    if not otp or not verify_otp(_email_change_otp_key(new_email), otp):
        raise AppError(OTP_VERIFICATION_FAILED, 400)

    user_id = uuid.UUID(g.user["id"])
    db = SessionLocal()
    try:
        if find_user_by_email(db, new_email):
            raise AppError("This email is already in use.", 409)
        update_user_email(db, user_id, new_email)
    finally:
        db.close()
    return {"email": new_email}, 200, None
