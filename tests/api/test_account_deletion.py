"""Deleting your own account (18 Dec 2026): the account is hidden at once and deleted for
good on day 30, unless they log back in and keep it.

What day 30 does (the old immediate delete, `account_purge.purge_account`) is tested here
too: the User row is anonymized (see the deleted_at column comment on the model for why it's
not a hard DELETE), and everything that belongs to this user alone (pieces, Scenes, hosted
events) is removed.
"""
from datetime import datetime, timedelta, timezone

from src.modules.auth.auth_controller import _hash_password
from src.modules.user.account_purge import purge_account
from src.shared.models.audit import AuditEvent
from src.shared.models.event import Event
from src.shared.models.piece import Piece
from src.shared.models.post import Post
from src.shared.models.user import User
from tests.factories import make_event, make_piece, make_user

PASSWORD = "correct horse battery staple"


def _user_with_password(db, **overrides):
    return make_user(db, password=_hash_password(PASSWORD), **overrides)


def _make_post(db, owner, **overrides):
    import uuid

    overrides.setdefault("media_url", "https://example.test/post.jpg")
    overrides.setdefault("media_type", "image")
    post = Post(id=uuid.uuid4(), user_id=owner.id, **overrides)
    db.add(post)
    db.commit()
    db.refresh(post)
    return post


# --- asking to delete -------------------------------------------------------------------------

def test_deleting_hides_the_account_for_30_days_and_erases_nothing(db, client, auth_headers):
    user = _user_with_password(db, name="Priya Patel", username="priyapatel")

    response = client.delete("/api/user/me", json={"password": PASSWORD},
                             headers=auth_headers(user))

    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["deleted"] is True
    assert data["accountState"] == "deletion_scheduled"
    db.refresh(user)
    assert user.hidden_at is not None
    assert user.deleted_at is None
    assert user.name == "Priya Patel" and user.username == "priyapatel"
    in_30_days = datetime.now(timezone.utc) + timedelta(days=30)
    assert abs((user.deletion_scheduled_for - in_30_days).total_seconds()) < 60


def test_the_new_endpoint_does_the_same_and_keeps_the_reason(db, client, auth_headers):
    user = _user_with_password(db)

    response = client.post("/api/user/me/delete", json={"password": PASSWORD, "reason": "privacy"},
                           headers=auth_headers(user))

    assert response.status_code == 200
    db.refresh(user)
    assert user.account_state == "deletion_scheduled"
    assert user.leave_reason == "privacy"


def test_the_wrong_password_is_rejected(db, client, auth_headers):
    user = _user_with_password(db)

    response = client.delete(
        "/api/user/me", json={"password": "not it"}, headers=auth_headers(user)
    )

    assert response.status_code == 401
    db.refresh(user)
    assert user.hidden_at is None and user.deleted_at is None


def test_asking_to_delete_is_in_the_admin_audit_log(db, client, auth_headers):
    admin = make_user(db, is_admin=True)
    leaving = _user_with_password(db, name="Sam Okafor", username="samokafor")

    client.delete("/api/user/me", json={"password": PASSWORD}, headers=auth_headers(leaving))

    body = client.get(
        "/api/admin/audit?action=account_deletion_requested", headers=auth_headers(admin)
    ).get_json()["data"]
    assert body["entries"]
    assert "samokafor" in body["entries"][0]["actorLabel"]


def test_their_pieces_and_scenes_are_kept_while_hidden(db, client, auth_headers):
    user = _user_with_password(db)
    piece = make_piece(db, user, status="live", is_for_sale=False)
    post = _make_post(db, user)

    client.delete("/api/user/me", json={"password": PASSWORD}, headers=auth_headers(user))

    db.expire_all()
    assert db.get(Piece, piece.id).deleted_at is None
    assert db.get(Post, post.id).deleted_at is None


# --- day 30: deleted for good -----------------------------------------------------------------

def _purge(db, user):
    purge_account(db, db.get(User, user.id))
    db.expire_all()


def test_day_30_anonymizes_the_account_and_records_it(db):
    user = _user_with_password(db, name="Priya Patel", username="priyapatel")
    original_username = user.username
    user_id = user.id

    _purge(db, user)

    row = db.query(AuditEvent).filter_by(subject_id=user_id, action="account_deleted").one()
    # The label has to survive the anonymization it was captured just ahead of.
    assert original_username in row.actor_label
    assert "Priya Patel" in row.actor_label
    anonymized = db.get(User, user_id)
    assert anonymized.username != original_username
    assert anonymized.deleted_at is not None
    assert anonymized.account_state == "deleted"


def test_day_30_deletes_a_live_piece(db):
    user = _user_with_password(db)
    piece = make_piece(db, user, status="live", is_for_sale=False)

    _purge(db, user)

    stored = db.get(Piece, piece.id)
    assert stored.status == "deleted"
    assert stored.deleted_at is not None


def test_day_30_leaves_a_sold_piece_alone(db):
    """It's the buyer's order history now, not just this seller's listing."""
    user = _user_with_password(db)
    piece = make_piece(db, user, status="sold", is_for_sale=False)

    _purge(db, user)

    stored = db.get(Piece, piece.id)
    assert stored.status == "sold"
    assert stored.deleted_at is None


def test_day_30_deletes_a_scene(db):
    user = _user_with_password(db)
    post = _make_post(db, user)

    _purge(db, user)

    stored = db.get(Post, post.id)
    assert stored.deleted_at is not None
    assert stored.status == "deleted"


def test_day_30_removes_a_draft_event(db):
    user = _user_with_password(db)
    event_id = make_event(db, user, status="draft").id

    _purge(db, user)

    assert db.get(Event, event_id) is None


def test_day_30_cancels_and_removes_a_published_event(db):
    user = _user_with_password(db)
    event_id = make_event(db, user, status="published").id

    _purge(db, user)

    assert db.get(Event, event_id) is None
