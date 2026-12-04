"""Share pages through the app (BACKEND_CHANGES B46). Needs the `studio3_test` database; the
no-database checks are in tests/unit/test_share_pages_b46.py."""
from tests.factories import make_piece, make_user

CRAWLER = {"User-Agent": "WhatsApp/2.23"}


def test_a_profile_link_previews_and_opens_the_app(db, client):
    user = make_user(db)
    page = client.get(f"/share/profile/{user.username.upper()}")
    assert page.status_code == 200
    assert f"studio3://profile/{user.username}".encode() in page.data


def test_a_draft_piece_link_shows_nothing(db, client):
    artist = make_user(db)
    draft = make_piece(db, artist, status="draft")
    page = client.get(f"/share/piece/{draft.id}", headers=CRAWLER)
    assert draft.title.encode() not in page.data


def test_a_private_accounts_piece_link_shows_nothing(db, client):
    artist = make_user(db)
    artist.profile_visibility = "private"
    db.commit()
    piece = make_piece(db, artist)
    page = client.get(f"/share/piece/{piece.id}", headers=CRAWLER)
    assert piece.title.encode() not in page.data
