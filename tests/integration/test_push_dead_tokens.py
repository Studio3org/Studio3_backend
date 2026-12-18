"""Dead push tokens are deleted when Firebase says they will never work again.

Before 18 Dec 2026 a token for an uninstalled app (or one from the old Firebase project) was
only logged, kept, and tried again on every later push to that user.
"""
import pytest
from firebase_admin import messaging

from src.shared.models.device import Device
from src.shared.notification import push_service
from tests.factories import make_user


@pytest.fixture
def firebase(monkeypatch):
    """Firebase answers per token: an exception instance to raise, or None to deliver."""
    answers = {}
    sent = []

    def _send(msg, app=None):
        sent.append(msg.token)
        answer = answers.get(msg.token)
        if answer is not None:
            raise answer
        return "projects/x/messages/1"

    monkeypatch.setattr(push_service, "_get_app", lambda: object())
    monkeypatch.setattr(messaging, "send", _send)
    return answers, sent


def _device(db, user, token, platform="android"):
    device = Device(user_id=user.id, platform=platform, push_token=token)
    db.add(device)
    db.commit()
    return device


def _tokens(db, user):
    db.expire_all()
    return {d.push_token for d in db.query(Device).filter_by(user_id=user.id)}


def test_dead_tokens_are_deleted_and_the_rest_kept(db, firebase):
    answers, sent = firebase
    user = make_user(db)
    for token in ("good", "uninstalled", "old-project", "flaky"):
        _device(db, user, token)
    answers["uninstalled"] = messaging.UnregisteredError("Requested entity was not found.")
    answers["old-project"] = messaging.SenderIdMismatchError("SenderId mismatch")
    answers["flaky"] = Exception("timed out")

    assert push_service.send_push(user.id, "Hi", "There") is True

    assert set(sent) == {"good", "uninstalled", "old-project", "flaky"}
    # A timeout or any other error is not proof the token is dead: it stays.
    assert _tokens(db, user) == {"good", "flaky"}


def test_the_next_push_skips_the_deleted_token(db, firebase):
    answers, sent = firebase
    user = make_user(db)
    _device(db, user, "good")
    _device(db, user, "uninstalled")
    answers["uninstalled"] = messaging.UnregisteredError("gone")

    push_service.send_push(user.id, "One", "First")
    sent.clear()
    push_service.send_push(user.id, "Two", "Second")

    assert sent == ["good"]


def test_only_dead_tokens_means_false_and_no_devices_left(db, firebase):
    answers, _ = firebase
    user = make_user(db)
    _device(db, user, "uninstalled")
    answers["uninstalled"] = messaging.UnregisteredError("gone")

    assert push_service.send_push(user.id, "Hi", "There") is False
    assert _tokens(db, user) == set()


def test_another_users_device_is_untouched(db, firebase):
    answers, _ = firebase
    me, other = make_user(db), make_user(db)
    _device(db, me, "mine-dead")
    _device(db, other, "theirs")
    answers["mine-dead"] = messaging.UnregisteredError("gone")

    push_service.send_push(me.id, "Hi", "There")

    assert _tokens(db, other) == {"theirs"}
