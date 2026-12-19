"""Deactivate, delete with 30 days to come back, and restore (18 Dec 2026, phase 1).

While an account is hidden nothing is erased; it is hidden from everyone else, and coming
back restores it exactly. See src/modules/user/account_hiding.py and account_lifecycle.py.
"""


from src.modules.auth.auth_controller import _hash_password
from src.modules.chat import chat_dao
from src.shared.models.dispute import Dispute
from src.shared.models.refund import Refund
from src.shared.models.social import Comment, Follow, Like, Save
from src.shared.models.user import User
from tests.factories import make_order, make_piece, make_user

PASSWORD = "correct horse battery staple"


def _person(db, **overrides):
    return make_user(db, password=_hash_password(PASSWORD), **overrides)


def _leave(client, auth_headers, user, mode="deactivate", **extra):
    return client.post(f"/api/user/me/{mode}", json={"password": PASSWORD, **extra},
                       headers=auth_headers(user))


def _login(client, user):
    return client.post("/api/auth/login", json={"username": user.email, "password": PASSWORD})


# --- hidden from everyone else ----------------------------------------------------------------

def test_a_deactivated_profile_and_its_pieces_are_hidden(db, client, auth_headers):
    artist = _person(db, username="hiddenartist", seller=True)
    piece = make_piece(db, artist, status="live", is_for_sale=False)
    viewer = make_user(db)

    assert client.get("/api/user/hiddenartist", headers=auth_headers(viewer)).status_code == 200
    assert _leave(client, auth_headers, artist).status_code == 200

    assert client.get("/api/user/hiddenartist", headers=auth_headers(viewer)).status_code == 404
    assert client.get("/api/users/hiddenartist/pieces", headers=auth_headers(viewer)).status_code == 404
    assert client.get(f"/api/pieces/{piece.id}", headers=auth_headers(viewer)).status_code == 404
    # Signed-out visitors too.
    assert client.get(f"/api/pieces/{piece.id}").status_code == 404


def test_their_likes_comments_and_follows_drop_out_of_counts(db, client, auth_headers):
    artist = make_user(db, username="stays")
    leaving = _person(db)
    piece = make_piece(db, artist, status="live", is_for_sale=False)
    db.add_all([
        Like(user_id=leaving.id, target_type="piece", target_id=piece.id),
        Comment(user_id=leaving.id, target_type="piece", target_id=piece.id, body="Lovely"),
        Follow(follower_id=leaving.id, following_id=artist.id, status="accepted"),
    ])
    db.commit()
    viewer = make_user(db)

    def counts():
        p = client.get(f"/api/pieces/{piece.id}", headers=auth_headers(viewer)).get_json()["data"]
        comments = client.get(f"/api/pieces/{piece.id}/comments", headers=auth_headers(viewer)).get_json()["data"]
        profile = client.get("/api/user/stays", headers=auth_headers(viewer)).get_json()["data"]
        items = comments.get("items", comments) if isinstance(comments, dict) else comments
        return p["likeCount"], len(items), profile["followersCount"]

    assert counts() == (1, 1, 1)
    _leave(client, auth_headers, leaving)
    assert counts() == (0, 0, 0)

    # And back exactly as it was.
    assert _login(client, leaving).status_code == 200
    assert counts() == (1, 1, 1)


def test_a_save_of_a_hidden_artists_piece_stops_counting(db, client, auth_headers):
    """Store check, 19 Dec 2026: the profile said 1 save while the list showed none."""
    artist = _person(db, username="savedartist")
    piece = make_piece(db, artist, status="live", is_for_sale=False)
    saver = make_user(db)
    db.add(Save(user_id=saver.id, target_type="piece", target_id=piece.id))
    db.commit()

    def saves():
        return client.get("/api/user/me", headers=auth_headers(saver)).get_json()["data"]["savesCount"]

    assert saves() == 1
    assert _leave(client, auth_headers, artist).status_code == 200
    assert saves() == 0
    assert _login(client, artist).status_code == 200  # back again
    assert saves() == 1


def test_a_sold_piece_stays_visible_to_its_buyer(db, client, auth_headers):
    seller = _person(db, seller=True)
    buyer = make_user(db)
    piece = make_piece(db, seller, status="sold", is_for_sale=False)
    make_order(db, buyer=buyer, seller=seller, piece=piece, status="completed")

    _leave(client, auth_headers, seller)

    assert client.get(f"/api/pieces/{piece.id}", headers=auth_headers(buyer)).status_code == 200


def test_leaving_signs_out_everywhere(db, client, auth_headers):
    user = _person(db)
    headers = auth_headers(user)

    assert client.post("/api/user/me/deactivate", json={"password": PASSWORD}, headers=headers).status_code == 200

    assert client.get("/api/user/me", headers=headers).status_code == 401


# --- the rules ----------------------------------------------------------------------------------

def test_deactivating_is_once_a_week(db, client, auth_headers):
    user = _person(db)
    assert _leave(client, auth_headers, user).status_code == 200
    assert _login(client, user).status_code == 200  # back

    again = _leave(client, auth_headers, user)

    assert again.status_code == 429
    assert "once a week" in again.get_json()["message"]
    check = client.get("/api/user/me/deletion-check", headers=auth_headers(user)).get_json()["data"]
    assert check["canDeactivate"] is False and check["canDeactivateAt"]
    # Deleting is still allowed.
    assert _leave(client, auth_headers, user, mode="delete").status_code == 200


def test_an_open_dispute_blocks_leaving(db, client, auth_headers):
    buyer = _person(db)
    seller = make_user(db, seller=True)
    order = make_order(db, buyer=buyer, seller=seller, status="completed")
    db.add(Dispute(order_id=order.id, opened_by_id=buyer.id, reason="Arrived damaged"))
    db.commit()

    for mode in ("deactivate", "delete"):
        response = _leave(client, auth_headers, buyer, mode=mode)
        assert response.status_code == 409
        assert "dispute" in response.get_json()["message"]
    check = client.get("/api/user/me/deletion-check", headers=auth_headers(buyer)).get_json()["data"]
    assert [b["kind"] for b in check["blockers"]] == ["open_dispute"]


def test_a_refund_in_progress_blocks_leaving(db, client, auth_headers):
    seller = _person(db, seller=True)
    buyer = make_user(db)
    order = make_order(db, buyer=buyer, seller=seller, status="cancelled")
    db.add(Refund(order_id=order.id, payment_intent_id="pi_test", leg="charge", amount_cents=100_00,
                  initiated_by_role="admin"))
    db.commit()

    response = _leave(client, auth_headers, seller, mode="delete")

    assert response.status_code == 409
    assert "refund" in response.get_json()["message"]


# --- coming back --------------------------------------------------------------------------------

def test_logging_in_restores_a_deactivated_account(db, client, auth_headers):
    user = _person(db)
    _leave(client, auth_headers, user, reason="not_using")

    response = _login(client, user)

    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["accountRestored"] == "deactivated"
    assert data["user"]["accountState"] == "active"
    db.refresh(user)
    assert user.hidden_at is None


def test_an_account_waiting_to_be_deleted_must_be_kept_to_log_in(db, client, auth_headers):
    user = _person(db)
    _leave(client, auth_headers, user, mode="delete")

    response = _login(client, user)

    assert response.status_code == 403
    body = response.get_json()
    assert "will be deleted on" in body["message"]
    data = body["data"]
    assert data["accountState"] == "deletion_scheduled"
    assert data["deletionScheduledFor"]
    db.refresh(user)
    assert user.hidden_at is not None, "logging in alone does not cancel the deletion"

    kept = client.post("/api/auth/restore-account", json={"restoreToken": data["restoreToken"]})

    assert kept.status_code == 200
    assert kept.get_json()["data"]["accessToken"]
    assert kept.get_json()["data"]["accountRestored"] == "deletion_scheduled"
    db.refresh(user)
    assert user.hidden_at is None and user.deletion_scheduled_for is None
    # Single use.
    assert client.post("/api/auth/restore-account", json={"restoreToken": data["restoreToken"]}).status_code == 400


def test_a_login_code_works_for_a_hidden_account(db, client, auth_headers, monkeypatch):
    """A forgotten password never stops someone coming back: codes still reach them."""
    from src.modules.auth import auth_controller

    sent = []
    monkeypatch.setattr(auth_controller, "send_email", lambda to, subject, html: sent.append(to) or True)
    user = _person(db)
    _leave(client, auth_headers, user)

    response = client.post("/api/auth/otp/generate", json={"email": user.email, "purpose": "login"})

    assert response.status_code == 200
    assert sent == [user.email]


# --- sellers coming back ----------------------------------------------------------------------

def test_a_returning_seller_can_put_their_pieces_back_on_sale(db, client, auth_headers):
    seller = _person(db, seller=True, payouts_enabled=True, stripe_account_id="acct_test")
    for_sale = make_piece(db, seller, status="live", is_for_sale=True)
    not_for_sale = make_piece(db, seller, status="live", is_for_sale=False)
    _leave(client, auth_headers, seller)
    db.expire_all()
    assert db.get(type(for_sale), for_sale.id).is_for_sale is False

    login = _login(client, seller).get_json()["data"]
    assert login["user"]["sellerReturn"] == {"pieces": 1, "auctions": 0}
    headers = {"Authorization": f"Bearer {login['accessToken']}"}
    offer = client.get("/api/user/me/seller-return", headers=headers).get_json()["data"]
    assert [p["id"] for p in offer["pieces"]] == [str(for_sale.id)]

    answer = client.post("/api/user/me/seller-return", json={"keepSelling": True, "relist": True},
                         headers=headers).get_json()["data"]

    assert answer["relisted"] == 1
    db.expire_all()
    back = db.get(type(for_sale), for_sale.id)
    assert back.is_for_sale is True and back.status == "live"
    assert db.get(type(not_for_sale), not_for_sale.id).is_for_sale is False
    assert db.get(User, seller.id).seller_return is None


def test_not_now_turns_selling_off(db, client, auth_headers):
    seller = _person(db, seller=True, payouts_enabled=True, stripe_account_id="acct_test")
    make_piece(db, seller, status="live", is_for_sale=True)
    _leave(client, auth_headers, seller)
    token = _login(client, seller).get_json()["data"]["accessToken"]

    client.post("/api/user/me/seller-return", json={"keepSelling": False},
                headers={"Authorization": f"Bearer {token}"})

    db.expire_all()
    user = db.get(User, seller.id)
    assert user.seller_enabled is False and user.seller_return is None


# --- chats -------------------------------------------------------------------------------------

def test_chats_show_a_hidden_person_as_studio_3_user_and_refuse_new_messages(db, client, auth_headers):
    me = make_user(db)
    leaving = _person(db, name="Esi Mensah", username="esi")
    conversation = chat_dao.create_conversation(db, me.id, leaving.id)
    chat_dao.create_message(db, conversation, leaving.id, "Is it still available?")
    _leave(client, auth_headers, leaving)

    inbox = client.get("/api/conversations", headers=auth_headers(me)).get_json()["data"]["items"]
    other = inbox[0]["otherParty"]
    assert other["name"] == "Studio 3 user" and other["username"] is None
    assert other["profilePhotoUrl"] is None and other["canMessage"] is False
    thread = client.get(f"/api/conversations/{conversation.id}", headers=auth_headers(me)).get_json()["data"]
    assert thread["otherParty"]["canMessage"] is False
    assert thread["messages"]["items"][0]["body"] == "Is it still available?", "old messages stay"

    sent = client.post(f"/api/conversations/{conversation.id}/messages", json={"body": "Hello?"},
                       headers=auth_headers(me))
    assert sent.status_code == 403


# --- nothing else reaches them ---------------------------------------------------------------

def test_no_emails_go_to_a_hidden_account_but_account_ones(db, client, auth_headers, monkeypatch):
    from src.shared.notification import email_service

    sent = []
    monkeypatch.setattr(email_service, "SES_FROM_EMAIL", "hello@studio-3.co")
    monkeypatch.setattr(email_service, "_get_ses_client",
                        lambda: type("C", (), {"send_email": lambda self, **kw: sent.append(kw)})())
    user = _person(db)
    _leave(client, auth_headers, user)
    sent.clear()

    assert email_service.send_email(user.email, "Event reminder", "<p>Tonight</p>") is False
    assert email_service.send_account_email(user.email, "Your code", "<p>123456</p>") is True
    assert len(sent) == 1


def test_no_pushes_go_to_a_hidden_account(db, client, auth_headers, monkeypatch):
    from src.shared.models.device import Device
    from src.shared.notification import push_service

    user = _person(db)
    db.add(Device(user_id=user.id, push_token="tok", platform="ios"))
    db.commit()
    seen = []
    monkeypatch.setattr(push_service, "_get_app", lambda: object())

    class _Messaging:
        Message = staticmethod(lambda **kw: kw)
        Notification = staticmethod(lambda **kw: kw)

        @staticmethod
        def send(msg, app=None):
            seen.append(msg)

    monkeypatch.setitem(__import__("sys").modules, "firebase_admin.messaging", _Messaging)
    _leave(client, auth_headers, user)

    assert push_service.send_push(user.id, "Hi", "There") is False
    assert seen == []


def test_the_admin_console_still_sees_hidden_accounts(db, client, auth_headers):
    admin = make_user(db, is_admin=True)
    seller = _person(db, seller=True)
    buyer = make_user(db)
    order = make_order(db, buyer=buyer, seller=seller, status="completed")
    _leave(client, auth_headers, seller, mode="delete")

    body = client.get(f"/api/admin/orders/{order.id}", headers=auth_headers(admin)).get_json()["data"]

    assert body["seller"]["accountState"] == "deletion_scheduled"
    assert body["seller"]["deletionScheduledFor"]
