"""Send push via Firebase Cloud Messaging (iOS/Android/Web). Mirrors email_service.py's fail-open pattern."""
import json
import os
import uuid
from typing import Optional

from src.shared.config.database import SessionLocal
from src.shared.models.device import Device
from src.shared.utils.logger import get_logger

logger = get_logger(__name__)

FIREBASE_SERVICE_ACCOUNT_PATH = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH", "")
FIREBASE_SERVICE_ACCOUNT_JSON = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "")

_firebase_app = None  # lazy-initialized singleton
_init_attempted = False


def _get_app():
    global _firebase_app, _init_attempted
    if _firebase_app is not None:
        return _firebase_app
    if _init_attempted:
        return None
    _init_attempted = True
    if not FIREBASE_SERVICE_ACCOUNT_PATH and not FIREBASE_SERVICE_ACCOUNT_JSON:
        return None
    try:
        import firebase_admin
        from firebase_admin import credentials

        if FIREBASE_SERVICE_ACCOUNT_PATH:
            cred = credentials.Certificate(FIREBASE_SERVICE_ACCOUNT_PATH)
        else:
            cred = credentials.Certificate(json.loads(FIREBASE_SERVICE_ACCOUNT_JSON))
        _firebase_app = firebase_admin.initialize_app(cred)
        return _firebase_app
    except Exception as e:
        logger.exception("Failed to initialize Firebase app: %s", e)
        return None


def _dead_token_errors() -> tuple:
    """Firebase's answers that mean a token will never work again, so it is deleted.

    - UnregisteredError: the app was uninstalled, or the token expired or was replaced.
    - SenderIdMismatchError: the token belongs to another Firebase project (the old one,
      before 21 Nov 2026).

    Anything else (a timeout, Firebase being down, a bad payload) keeps the token.
    """
    try:
        from firebase_admin import messaging
    except ImportError:  # firebase_admin not installed: nothing is ever sent
        return ()
    return (messaging.UnregisteredError, messaging.SenderIdMismatchError)


_DEAD_TOKEN_ERRORS = _dead_token_errors()


def _remove_devices(db, devices) -> None:
    """Deletes devices whose tokens Firebase reports as dead. Never raises: the push itself is
    done. If the app is still installed it registers its current token on the next launch."""
    try:
        for device in devices:
            db.delete(device)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning("Could not remove dead push tokens: %s", e)


def send_push(user_id: uuid.UUID, title: str, body: str, data: Optional[dict] = None) -> bool:
    """Send a push notification to all of a user's registered devices.

    Fails open like send_email: never raises, logs and returns False on any problem
    (unconfigured Firebase, no devices, or a send error for any individual token).
    """
    app = _get_app()
    if app is None:
        logger.warning("Firebase not configured; skipping push to user %s", user_id)
        return False
    db = SessionLocal()
    try:
        from src.shared.models.user import User

        # No pushes to a hidden account (deactivated, or waiting to be deleted).
        devices = (
            db.query(Device)
            .join(User, User.id == Device.user_id)
            .filter(Device.user_id == user_id, User.hidden_at.is_(None))
            .all()
        )
        if not devices:
            return False
        from firebase_admin import messaging

        ok_any = False
        dead = []
        for device in devices:
            try:
                msg = messaging.Message(
                    notification=messaging.Notification(title=title, body=body),
                    data={k: str(v) for k, v in (data or {}).items()},
                    token=device.push_token,
                )
                messaging.send(msg, app=app)
                ok_any = True
            except _DEAD_TOKEN_ERRORS as e:
                dead.append(device)
                logger.info("Push token for device %s is dead (%s); removing it", device.id, type(e).__name__)
            except Exception as e:
                logger.warning("Push failed for device %s: %s", device.id, e)
        if dead:
            _remove_devices(db, dead)
        return ok_any
    except Exception as e:
        logger.exception("send_push failed for user %s: %s", user_id, e)
        return False
    finally:
        db.close()
