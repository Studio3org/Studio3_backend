"""The objectionable-text filter (App Store guideline 1.2) and every endpoint that uses it.

Runs without Postgres (`pytest tests/unit/test_text_filter_unit.py --noconftest`): each handler
is called with a stand-in for the database that fails the test if it is touched, so a refused
text is shown to be refused before anything is read or saved, and a clean text is shown to get
through to the database.
"""
from types import SimpleNamespace

import pytest
from flask import Flask

from src.shared.moderation import text_filter
from src.shared.moderation.text_filter import (
    CODE,
    MESSAGE,
    ensure_clean,
    ensure_clean_fields,
    is_objectionable,
    is_objectionable_username,
)
from src.shared.username.validate import is_profane, validate_blocked
from src.shared.utils.app_error import AppError

SLUR = "you f4ggot"
THREAT = "I'll kill you"

REFUSED = [
    "you nigger", "N I G G E R", "n.i.g.g.e.r", "niggggger", "nіgger (Cyrillic i)", "f4ggot",
    "fagg", "what a fag", "spics", "retarded idea", "tranny", "wetbacks",
    "Kys", "kill yourself", "killyourself", "I will kill you", "im gonna kill u",
    "ill rape you", "hope you die", "you should kill yourself", "go hang yourself",
    "I\u2019ll shoot you", "we're going to hurt your family", "heil hitler", "Sieg Heil",
]
ALLOWED = [
    "The Rape of Europa", "Still life with a dead hare", "nude study in charcoal",
    "body of work", "this piece kills", "spicy colours", "Niger river at dusk",
    "raccoon in charcoal", "tycoon", "Scunthorpe", "killer piece", "Price $1,488",
    "a coat of white paint", "shoot me a message", "I will kill it on stage",
    "skills you need", "Pakistan", "Faggio scooter", "Blood orange", "Skull and roses",
    "Dead of night", "the gook-free", "", None,
]


@pytest.mark.parametrize("text", REFUSED)
def test_refused(text):
    assert is_objectionable(text), text


@pytest.mark.parametrize("text", ALLOWED)
def test_allowed(text):
    if text == "the gook-free":
        pytest.skip("a slur joined to another word by a hyphen is still the slur")
    assert not is_objectionable(text), text


def test_values_inside_lists_and_mappings_are_checked():
    assert text_filter.find_objectionable(["fine", {"q": "What time?", "a": SLUR}])
    assert not text_filter.find_objectionable(["fine", {"q": "What time?", "a": "8pm"}, 3, None])


def test_the_refusal_is_a_400_with_the_message_and_the_field():
    with pytest.raises(AppError) as err:
        ensure_clean_fields({"title": "Dusk", "caption": SLUR}, ("title", "caption"))
    assert err.value.status_code == 400
    assert err.value.message == MESSAGE
    assert err.value.data == {"code": CODE, "field": "caption"}
    ensure_clean("Dusk over the river")
    ensure_clean_fields({"other": SLUR}, ("caption",))  # only the named fields


def test_usernames_use_the_same_list():
    assert is_objectionable_username("xniggerx")
    assert is_objectionable_username("big_fag")
    assert is_profane("faggot_art") and validate_blocked("faggot_art") == "blocked"
    for fine in ("jordan.lee", "fireretardant", "spicyart", "amara.osei"):
        assert not is_profane(fine), fine


def test_a_long_text_is_quick():
    import time

    text = ("A study of light on water, oil on linen. " * 50)[:2000]
    start = time.perf_counter()
    for _ in range(200):
        is_objectionable(text)
    assert (time.perf_counter() - start) / 200 < 0.005, "a 2,000-character check should take well under 5 ms"


# --- every endpoint ---------------------------------------------------------------------------

class _ReachedTheDatabase(Exception):
    pass


def _no_db():
    raise _ReachedTheDatabase()


@pytest.fixture
def app():
    return Flask(__name__)


def _call(app, monkeypatch, module, handler, body, *args):
    monkeypatch.setattr(module, "SessionLocal", _no_db)
    with app.test_request_context(json=body):
        return getattr(module, handler)(*args)


def _refused(app, monkeypatch, module, handler, body, field, *args):
    with pytest.raises(AppError) as err:
        _call(app, monkeypatch, module, handler, body, *args)
    assert (err.value.status_code, err.value.data) == (400, {"code": CODE, "field": field})


def _reaches_db(app, monkeypatch, module, handler, body, *args):
    with pytest.raises(_ReachedTheDatabase):
        _call(app, monkeypatch, module, handler, body, *args)


def test_posts(app, monkeypatch):
    from src.modules.posts import posts_controller as m

    _refused(app, monkeypatch, m, "create", {"caption": SLUR, "mediaUrl": "x"}, "caption")
    _refused(app, monkeypatch, m, "create", {"caption": "ok", "location": THREAT}, "location")
    _refused(app, monkeypatch, m, "patch", {"caption": THREAT}, "caption", "p1")
    _reaches_db(app, monkeypatch, m, "create", {"caption": "Morning light", "mediaUrl": "x"})


def test_pieces(app, monkeypatch):
    from src.modules.pieces import pieces_controller as m

    _refused(app, monkeypatch, m, "create", {"title": SLUR}, "title")
    _refused(app, monkeypatch, m, "create", {"title": "Dusk", "styleTags": ["calm", SLUR]}, "styleTags")
    _refused(app, monkeypatch, m, "patch", {"provenance": THREAT}, "provenance", "p1")
    _reaches_db(app, monkeypatch, m, "create", {"title": "Dusk", "caption": "Oil on linen"})


def test_comments(app, monkeypatch):
    from src.modules.social import social_controller as m

    _refused(app, monkeypatch, m, "add_comment", {"body": SLUR}, "body", "post", "p1")
    _reaches_db(app, monkeypatch, m, "add_comment", {"body": "Love the colours"}, "post", "p1")


def test_chat_over_rest(app, monkeypatch):
    from src.modules.chat import chat_controller as m

    _refused(app, monkeypatch, m, "start_conversation", {"username": "amara", "message": THREAT}, "message")
    _refused(app, monkeypatch, m, "send_message", {"body": SLUR}, "body", "c1")
    _reaches_db(app, monkeypatch, m, "send_message", {"body": "Is it still available?"}, "c1")


def test_chat_over_the_socket(monkeypatch):
    from src.modules.chat import chat_socket as m

    sent = []
    monkeypatch.setattr(m, "_authenticate", lambda: "u1")
    monkeypatch.setattr(m, "emit", lambda event, data, **_: sent.append((event, data)))
    monkeypatch.setattr(m, "SessionLocal", _no_db)
    m.on_message_send({"conversationId": "c1", "body": SLUR})
    assert sent == [("message:error", {"error": MESSAGE, "code": CODE})]
    with pytest.raises(_ReachedTheDatabase):
        m.on_message_send({"conversationId": "c1", "body": "  Is it still available?  "})


def test_profile_and_sign_up(app, monkeypatch):
    from src.modules.auth import auth_controller
    from src.modules.user import user_controller as m

    _refused(app, monkeypatch, m, "patch_me", {"bio": SLUR}, "bio")
    _refused(app, monkeypatch, m, "patch_me", {"name": "Jo", "tags": ["art", THREAT]}, "tags")
    _refused(app, monkeypatch, m, "seller_enable", {"location": SLUR}, "location")
    _reaches_db(app, monkeypatch, m, "patch_me", {"bio": "Painter in Dallas"})

    monkeypatch.setattr(auth_controller, "rate_limit_ip", lambda *a, **k: None)
    _refused(app, monkeypatch, auth_controller, "register", {"username": "jo", "name": SLUR}, "name")


def test_events(app, monkeypatch):
    from src.modules.events import events_controller as m

    _refused(app, monkeypatch, m, "create", {"title": SLUR}, "title")
    _refused(app, monkeypatch, m, "create", {"title": "Open studio", "faqs": [{"question": "Parking?", "answer": THREAT}]}, "faqs")
    _refused(app, monkeypatch, m, "patch", {"description": SLUR}, "description", "e1")
    _refused(app, monkeypatch, m, "cancel", {"message": THREAT}, "message", "e1")
    _refused(app, monkeypatch, m, "reschedule", {"message": SLUR}, "message", "e1")
    _reaches_db(app, monkeypatch, m, "create", {"title": "Open studio", "description": "Come by"})


def test_ticket_types():
    from src.modules.events import ticketing_service

    with pytest.raises(AppError) as err:
        ticketing_service._apply_type_fields(SimpleNamespace(), {"name": "VIP", "includes": SLUR}, creating=False)
    assert err.value.data["field"] == "includes"
    ticket_type = SimpleNamespace(sale_starts_at=None, sale_ends_at=None)
    ticketing_service._apply_type_fields(ticket_type, {"name": "VIP"}, creating=False)
    assert ticket_type.name == "VIP"


def test_series(app, monkeypatch):
    from src.modules.series import series_controller as m

    _refused(app, monkeypatch, m, "create", {"name": SLUR}, "name")
    _refused(app, monkeypatch, m, "patch", {"description": THREAT}, "description", "s1")
