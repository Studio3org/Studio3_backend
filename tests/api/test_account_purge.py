"""Day 30: the daily job that deletes accounts for good (18 Dec 2026, phase 2).

src/modules/user/account_purge.py: the 3-day reminder, the deletion with its five fixes
(Stripe payout account, Stripe customer, addresses, content deleted outright, media), the
re-check of blockers, and the retries listed in admin Needs attention.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from src.modules.user import account_purge
from src.shared.models.address import Address
from src.shared.models.dispute import Dispute
from src.shared.models.piece import Piece
from src.shared.models.post import Post
from src.shared.models.social import Like
from src.shared.models.user import User
from tests.factories import make_address, make_order, make_piece, make_user

NOW = datetime.now(timezone.utc)


@pytest.fixture
def emails(monkeypatch):
    sent = []
    from src.shared.notification import email_service

    monkeypatch.setattr(email_service, "send_account_email",
                        lambda to, subject, html: sent.append((to, subject)) or True)
    return sent


@pytest.fixture
def stripe_ok(monkeypatch):
    """Stripe and S3 answer: every clean-up step succeeds."""
    calls = []
    monkeypatch.setattr(account_purge, "_close_payout_account", lambda acct: calls.append(("close", acct)))
    monkeypatch.setattr(account_purge, "_delete_customer", lambda cus: calls.append(("customer", cus)))
    monkeypatch.setattr(account_purge, "_delete_media", lambda db, user, prefix: calls.append(("media", prefix)))
    return calls


def _scheduled(db, *, due_in=timedelta(days=-1), email=None, **overrides):
    user = make_user(db, **overrides)
    if email:
        user.email = email
    user.hidden_at = NOW - timedelta(days=30)
    user.account_state = "deletion_scheduled"
    user.deletion_scheduled_for = NOW + due_in
    db.commit()
    return user


def _post(db, owner):
    post = Post(id=uuid.uuid4(), user_id=owner.id, media_url="https://example.test/p.jpg", media_type="image")
    db.add(post)
    db.commit()
    return post


def test_day_30_deletes_the_account_and_everything_it_alone_owns(db, emails, stripe_ok):
    user = _scheduled(db, username="leaving", email="leaving@example.test", seller=True,
                      stripe_account_id="acct_leaving", stripe_customer_id="cus_leaving")
    make_address(db, user)
    live = make_piece(db, user, status="live", is_for_sale=False)
    sold = make_piece(db, user, status="sold", is_for_sale=False)
    post = _post(db, user)
    fan = make_user(db)
    db.add(Like(user_id=fan.id, target_type="piece", target_id=live.id))
    db.commit()
    live_id, sold_id, post_id, user_id = live.id, sold.id, post.id, user.id

    result = account_purge.run_due(db, now=NOW)

    assert result["deleted"] == 1
    db.expire_all()
    gone = db.get(User, user_id)
    assert gone.deleted_at is not None and gone.account_state == "deleted"
    assert gone.name == "Deleted account" and gone.email != "leaving@example.test"
    assert gone.stripe_account_id is None and gone.stripe_customer_id is None
    assert gone.purge_pending is None and gone.purge_finished_at is not None
    assert db.query(Address).filter_by(user_id=user_id).count() == 0
    assert db.get(Piece, live_id) is None, "deleted outright, not just marked"
    assert db.query(Like).filter_by(target_id=live_id).count() == 0
    assert db.get(Post, post_id) is None
    assert db.get(Piece, sold_id).status == "sold", "the buyer's history stays"
    assert sorted(stripe_ok) == [("close", "acct_leaving"), ("customer", "cus_leaving"), ("media", "leaving/")]
    assert emails == [("leaving@example.test", "Your Studio 3 account has been deleted")]


def test_a_piece_with_an_auction_behind_it_stays_marked_deleted(db, stripe_ok, emails):
    from tests.factories import make_auction

    user = _scheduled(db, seller=True)
    piece = make_piece(db, user, status="live", is_for_sale=True, listing_type="auction")
    make_auction(db, piece, user)
    piece_id = piece.id

    account_purge.run_due(db, now=NOW)

    db.expire_all()
    kept = db.get(Piece, piece_id)
    assert kept is not None and kept.deleted_at is not None


def test_not_yet_due_is_left_alone_but_reminded_three_days_before(db, emails, stripe_ok):
    user = _scheduled(db, due_in=timedelta(days=2, hours=12), email="soon@example.test")
    later = _scheduled(db, due_in=timedelta(days=20))

    first = account_purge.run_due(db, now=NOW)
    second = account_purge.run_due(db, now=NOW + timedelta(hours=1))

    assert first["reminded"] == 1 and second["reminded"] == 0
    assert emails == [("soon@example.test", "Your Studio 3 account will be deleted in 3 days")]
    db.expire_all()
    assert db.get(User, user.id).deleted_at is None
    assert db.get(User, later.id).deletion_reminded_at is None


def test_a_dispute_opened_while_hidden_holds_the_deletion(db, client, auth_headers, emails, stripe_ok):
    user = _scheduled(db)
    seller = make_user(db, seller=True)
    order = make_order(db, buyer=user, seller=seller, status="completed")
    db.add(Dispute(order_id=order.id, opened_by_id=user.id, reason="Never arrived"))
    db.commit()
    admin = make_user(db, is_admin=True)

    result = account_purge.run_due(db, now=NOW)

    assert result == {"reminded": 0, "deleted": 0, "held": 1, "finished": 0}
    db.expire_all()
    assert db.get(User, user.id).deleted_at is None and db.get(User, user.id).hidden_at is not None
    rows = client.get("/api/admin/disputes", headers=auth_headers(admin)).get_json()["data"]["accounts"]
    assert [(r["kind"], r["userId"]) for r in rows] == [("deletion_held", str(user.id))]
    assert "dispute" in rows[0]["detail"]


def test_a_clean_up_that_fails_is_kept_listed_and_retried(db, client, auth_headers, emails, monkeypatch):
    user = _scheduled(db, stripe_account_id="acct_money")
    monkeypatch.setattr(account_purge, "_close_payout_account", lambda acct: "12.00 still in the Stripe balance")
    monkeypatch.setattr(account_purge, "_delete_media", lambda db, user, prefix: None)
    admin = make_user(db, is_admin=True)

    account_purge.run_due(db, now=NOW)

    db.expire_all()
    stuck = db.get(User, user.id)
    assert stuck.deleted_at is not None, "a failed Stripe call never stops the deletion"
    assert stuck.purge_pending["stripeAccount"] == "acct_money"
    assert stuck.purge_finished_at is None
    rows = client.get("/api/admin/disputes", headers=auth_headers(admin)).get_json()["data"]["accounts"]
    assert rows[0]["kind"] == "cleanup_pending"
    assert "12.00 still in the Stripe balance" in rows[0]["detail"]

    # The next day the balance is paid out.
    monkeypatch.setattr(account_purge, "_close_payout_account", lambda acct: None)
    assert account_purge.run_due(db, now=NOW + timedelta(days=1))["finished"] == 1
    db.expire_all()
    done = db.get(User, user.id)
    assert done.purge_pending is None and done.stripe_account_id is None and done.purge_finished_at


# --- the Stripe and S3 steps themselves ---------------------------------------------------------

class _Stripe:
    def __init__(self, available=0, pending=0, payouts=()):
        self.closed = []
        test = self

        class Balance:
            @staticmethod
            def retrieve(stripe_account):
                return {"available": [{"amount": available}], "pending": [{"amount": pending}]}

        class Payout:
            @staticmethod
            def list(stripe_account, limit):
                return {"data": [{"status": s} for s in payouts]}

        class Account:
            @staticmethod
            def delete(acct):
                test.closed.append(("v1", acct))

        self.Balance, self.Payout, self.Account = Balance, Payout, Account


def _with_stripe(monkeypatch, fake, v2_fails=False):
    from types import SimpleNamespace

    from src.shared.config import stripe_client

    def close(acct, params):
        if v2_fails:
            raise RuntimeError("not a v2 account")
        fake.closed.append(("v2", acct, tuple(params["applied_configurations"])))

    monkeypatch.setattr(stripe_client, "stripe_configured", lambda: True)
    monkeypatch.setattr(stripe_client, "get_stripe", lambda: fake)
    monkeypatch.setattr(stripe_client, "get_stripe_v2", lambda: SimpleNamespace(
        v2=SimpleNamespace(core=SimpleNamespace(accounts=SimpleNamespace(close=close)))))


def test_a_payout_account_with_money_in_it_is_never_closed(monkeypatch):
    fake = _Stripe(pending=1200)
    _with_stripe(monkeypatch, fake)

    assert account_purge._close_payout_account("acct_1") == "12.00 still in the Stripe balance"
    assert fake.closed == []


def test_a_payout_on_its_way_to_the_bank_waits(monkeypatch):
    fake = _Stripe(payouts=("in_transit",))
    _with_stripe(monkeypatch, fake)

    assert "on its way" in account_purge._close_payout_account("acct_1")
    assert fake.closed == []


def test_an_empty_payout_account_is_closed(monkeypatch):
    fake = _Stripe(payouts=("paid",))
    _with_stripe(monkeypatch, fake)

    assert account_purge._close_payout_account("acct_1") is None
    assert fake.closed == [("v2", "acct_1", ("recipient",))]


def test_an_account_made_the_v1_way_is_closed_through_v1(monkeypatch):
    fake = _Stripe()
    _with_stripe(monkeypatch, fake, v2_fails=True)

    assert account_purge._close_payout_account("acct_old") is None
    assert fake.closed == [("v1", "acct_old")]


def test_media_files_go_but_ones_others_still_see_stay(db, monkeypatch):
    from src.modules.chat import chat_dao
    from src.shared.storage import s3_client, s3_service

    base = "https://media.example.test"
    monkeypatch.setattr(s3_service, "get_public_base_url", lambda: base)
    monkeypatch.setattr(s3_service, "_effective_base_url", lambda: base)
    user = make_user(db, username="leaving")
    friend = make_user(db)
    sold = make_piece(db, user, status="sold", is_for_sale=False)
    sold.media_url = f"{base}/leaving/sold.jpg"
    db.commit()
    conversation = chat_dao.create_conversation(db, user.id, friend.id)
    chat_dao.create_message(db, conversation, user.id, None, image_url=f"{base}/leaving/chat.jpg")
    keys = ["leaving/sold.jpg", "leaving/sold@480-ab12.jpg", "leaving/chat.jpg",
            "leaving/avatar.jpg", "leaving/scene.mp4", "leaving/old@480-ff00.jpg"]
    deleted = []

    class _Client:
        def get_paginator(self, name):
            return type("P", (), {"paginate": lambda self, **kw: [{"Contents": [{"Key": k} for k in keys]}]})()

        def delete_objects(self, Bucket, Delete):
            deleted.extend(o["Key"] for o in Delete["Objects"])

    monkeypatch.setattr(s3_client, "s3_configured", lambda: True)
    monkeypatch.setattr(s3_client, "get_s3_client", lambda: _Client())
    monkeypatch.setattr(s3_client, "get_bucket", lambda: "bucket")

    assert account_purge._delete_media(db, user, "leaving/") is None
    assert sorted(deleted) == ["leaving/avatar.jpg", "leaving/old@480-ff00.jpg", "leaving/scene.mp4"]


# --- accounts deleted the old way --------------------------------------------------------------

def test_the_clean_up_script_finishes_accounts_deleted_the_old_way(db, stripe_ok):
    import importlib.util
    from pathlib import Path

    from src.shared.models.audit import AUDIT_ACCOUNT_DELETED, AuditEvent

    old = make_user(db, username="deleted_abc", stripe_account_id="acct_abott", name="Deleted user")
    old.deleted_at = NOW - timedelta(days=20)
    db.add(AuditEvent(action=AUDIT_ACCOUNT_DELETED, actor_type="user", actor_label="Abbott (@abott)",
                      subject_type="user", subject_id=old.id))
    make_address(db, old)
    db.commit()
    spec = importlib.util.spec_from_file_location(
        "finish_old_deletions", Path(__file__).resolve().parents[2] / "scripts" / "finish_old_deletions.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    assert script.main(apply=False) == 0
    db.expire_all()
    assert db.query(Address).filter_by(user_id=old.id).count() == 1, "a dry run changes nothing"

    script.main(apply=True)

    db.expire_all()
    done = db.get(User, old.id)
    assert db.query(Address).filter_by(user_id=old.id).count() == 0
    assert ("close", "acct_abott") in stripe_ok and ("media", "abott/") in stripe_ok
    assert done.purge_finished_at is not None and done.name == "Deleted account"


def test_the_job_is_scheduled_daily():
    from src.jobs.celery_app import celery_app

    assert celery_app.conf.beat_schedule["account-deletions"]["task"] == "accounts.delete_due"
    assert "accounts.delete_due" in celery_app.tasks


def test_after_day_30_orders_keep_the_name_and_chats_show_deleted_account(db, client, auth_headers,
                                                                        emails, stripe_ok):
    from src.modules.chat import chat_dao

    seller = _scheduled(db, name="Ama Owusu", username="amaowusu", seller=True)
    buyer = make_user(db)
    piece = make_piece(db, seller, status="sold", is_for_sale=False)
    order = make_order(db, buyer=buyer, seller=seller, piece=piece, status="completed")
    conversation = chat_dao.create_conversation(db, buyer.id, seller.id)
    chat_dao.create_message(db, conversation, seller.id, "Shipped today")

    account_purge.run_due(db, now=NOW)

    db.expire_all()
    assert order.seller_name_snapshot == "Ama Owusu (@amaowusu)"
    thread = client.get(f"/api/conversations/{conversation.id}", headers=auth_headers(buyer)).get_json()["data"]
    assert thread["otherParty"]["name"] == "Deleted account"
    assert thread["otherParty"]["username"] is None and thread["otherParty"]["canMessage"] is False
    assert thread["messages"]["items"][0]["body"] == "Shipped today"
    gone_handle = db.get(User, seller.id).username
    assert client.get(f"/api/user/{gone_handle}", headers=auth_headers(buyer)).status_code == 404
