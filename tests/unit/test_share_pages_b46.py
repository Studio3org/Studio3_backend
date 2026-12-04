"""Share pages show only what a signed-out person may see; profiles get one (BACKEND_CHANGES B46).

Runs without a database: `pytest tests/unit/test_share_pages_b46.py --noconftest`.
"""
import uuid
from types import SimpleNamespace

import pytest
from flask import Flask

from src.modules.share import share_routes
from src.shared.config import app_links

BROWSER = {"User-Agent": "Mozilla/5.0 (iPhone)"}
CRAWLER = {"User-Agent": "WhatsApp/2.23"}


class _Db:
    def close(self):
        pass


def _user(**kw):
    base = dict(
        id=uuid.uuid4(),
        username="sarahsunnyart",
        name="Sarah Osmei",
        bio="Oil, mostly figures.",
        image="https://cdn/sarah.jpg",
        profile_visibility="public",
        deleted_at=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def app(monkeypatch):
    flask_app = Flask(__name__, template_folder="../../src/templates")
    flask_app.register_blueprint(share_routes.share_bp, url_prefix="/share")
    monkeypatch.setattr(share_routes, "SessionLocal", _Db)
    return flask_app


def _get(app, path, headers=BROWSER):
    return app.test_client().get(path, headers=headers)


# --- profiles -------------------------------------------------------------------------------

def test_a_profile_has_a_share_page_that_opens_the_app(app, monkeypatch):
    user = _user()
    monkeypatch.setattr(share_routes, "find_user_by_username_or_history", lambda _db, name: (user, False))
    page = _get(app, "/share/profile/SarahSunnyArt")
    assert page.status_code == 200
    assert b"studio3://profile/sarahsunnyart" in page.data
    assert b"Sarah Osmei on Studio 3" in page.data

    preview = _get(app, "/share/profile/sarahsunnyart", CRAWLER)
    assert b"Oil, mostly figures." in preview.data
    assert b"https://cdn/sarah.jpg" in preview.data


def test_a_private_profile_shows_its_name_only(app, monkeypatch):
    user = _user(profile_visibility="private")
    monkeypatch.setattr(share_routes, "find_user_by_username_or_history", lambda _db, name: (user, False))
    preview = _get(app, "/share/profile/sarahsunnyart", CRAWLER)
    assert b"Sarah Osmei on Studio 3" in preview.data
    assert b"This account is private." in preview.data
    assert b"Oil, mostly figures." not in preview.data


@pytest.mark.parametrize("found", [None, "deleted"])
def test_an_unknown_or_deleted_profile_is_not_found(app, monkeypatch, found):
    user = None if found is None else _user(deleted_at="2026-12-01")
    monkeypatch.setattr(share_routes, "find_user_by_username_or_history", lambda _db, name: (user, False))
    assert _get(app, "/share/profile/ghost").status_code == 302
    assert b"Sarah" not in _get(app, "/share/profile/ghost", CRAWLER).data


# --- pieces, Scenes, series -------------------------------------------------------------------

def _piece(status="live"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        title="Bodies in Color",
        caption="Secret draft notes",
        media_url="https://cdn/p.jpg",
        status=status,
    )


@pytest.mark.parametrize("status", ["live", "reserved", "sold", "auction_won"])
def test_a_public_piece_is_previewed(app, monkeypatch, status):
    piece = _piece(status)
    monkeypatch.setattr(share_routes, "get_piece", lambda _db, _id: piece)
    monkeypatch.setattr(share_routes, "get_user_by_id", lambda _db, _id: _user())
    page = _get(app, f"/share/piece/{piece.id}", CRAWLER)
    assert page.status_code == 200
    assert b"Bodies in Color" in page.data


@pytest.mark.parametrize("status", ["draft", "delisted"])
def test_a_draft_or_hidden_piece_is_not(app, monkeypatch, status):
    piece = _piece(status)
    monkeypatch.setattr(share_routes, "get_piece", lambda _db, _id: piece)
    monkeypatch.setattr(share_routes, "get_user_by_id", lambda _db, _id: _user())
    assert _get(app, f"/share/piece/{piece.id}").status_code == 302
    assert b"Secret draft notes" not in _get(app, f"/share/piece/{piece.id}", CRAWLER).data


def test_a_private_accounts_piece_scene_and_series_are_not_previewed(app, monkeypatch):
    private = _user(profile_visibility="private")
    piece = _piece()
    post = SimpleNamespace(
        id=uuid.uuid4(), user_id=private.id, status="live", caption="Private studio",
        thumbnail_url=None, media_url="https://cdn/s.jpg", media_type="image",
    )
    series = SimpleNamespace(id=uuid.uuid4(), user_id=private.id, name="Hidden series", description=None)
    monkeypatch.setattr(share_routes, "get_piece", lambda _db, _id: piece)
    monkeypatch.setattr(share_routes, "get_user_by_id", lambda _db, _id: private)
    monkeypatch.setattr(share_routes.series_dao, "get_series", lambda _db, _id: series)
    from src.modules.posts import posts_dao

    monkeypatch.setattr(posts_dao, "get_post", lambda _db, _id: post)
    for path, secret in [
        (f"/share/piece/{piece.id}", b"Bodies in Color"),
        (f"/share/post/{post.id}", b"Private studio"),
        (f"/share/series/{series.id}", b"Hidden series"),
    ]:
        assert _get(app, path).status_code == 302, path
        assert secret not in _get(app, path, CRAWLER).data, path


# --- app links --------------------------------------------------------------------------------

def test_scene_and_profile_links_open_the_app(monkeypatch):
    monkeypatch.setenv("IOS_TEAM_ID", "5XVXDNBNKN")
    paths = {c["/"] for c in app_links.apple_app_site_association()["applinks"]["details"][0]["components"]}
    assert {"/share/post/*", "/share/profile/*"} <= paths
