"""Series made from the profile, and Edit saving Made with AI (BACKEND_CHANGES B45).

Needs the test database (`studio3_test`); the no-database checks are in
tests/unit/test_series_create_b45.py.
"""
import uuid

from tests.factories import make_piece, make_user


def _series(client, auth_headers, user, name, piece_ids):
    return client.post(
        "/api/series",
        json={"name": name, "pieceIds": [str(p) for p in piece_ids]},
        headers=auth_headers(user),
    )


def test_new_series_takes_the_pieces_in_order_and_moves_one_from_another(db, client, auth_headers):
    artist = make_user(db)
    a, b, c = (make_piece(db, artist) for _ in range(3))
    first = _series(client, auth_headers, artist, "Strolls", [c.id])
    assert first.status_code == 201, first.get_json()

    made = _series(client, auth_headers, artist, "Bodies in Color", [b.id, c.id, a.id])
    assert made.status_code == 201, made.get_json()
    assert made.get_json()["data"]["pieceIds"] == [str(b.id), str(c.id), str(a.id)]

    old = client.get(f"/api/series/{first.get_json()['data']['id']}", headers=auth_headers(artist))
    assert old.get_json()["data"]["pieceIds"] == []


def test_someone_elses_piece_makes_no_series(db, client, auth_headers):
    artist, other = make_user(db), make_user(db)
    mine, theirs = make_piece(db, artist), make_piece(db, other)
    refused = _series(client, auth_headers, artist, "Mixed", [mine.id, theirs.id])
    assert refused.status_code == 404
    bad = client.post(
        "/api/series",
        json={"name": "Bad", "pieceIds": ["not-a-uuid"]},
        headers=auth_headers(artist),
    )
    assert bad.status_code == 404
    listed = client.get(f"/api/users/{artist.username}/series", headers=auth_headers(artist))
    assert listed.get_json()["data"] == []


def test_the_profile_pieces_say_which_series_they_are_in(db, client, auth_headers):
    artist = make_user(db)
    grouped, loose = make_piece(db, artist), make_piece(db, artist)
    _series(client, auth_headers, artist, "Strolls", [grouped.id])
    pieces = client.get(f"/api/users/{artist.username}/pieces", headers=auth_headers(artist)).get_json()["data"]
    by_id = {p["id"]: p for p in pieces}
    assert by_id[str(grouped.id)]["series"]["name"] == "Strolls"
    assert by_id[str(loose.id)]["series"] is None


def test_edit_saves_made_with_ai(db, client, auth_headers):
    artist = make_user(db)
    piece = make_piece(db, artist)
    on = client.patch(f"/api/pieces/{piece.id}", json={"aiDisclosed": True}, headers=auth_headers(artist))
    assert on.status_code == 200, on.get_json()
    assert on.get_json()["data"]["aiDisclosed"] is True
    off = client.patch(f"/api/pieces/{piece.id}", json={"aiDisclosed": False}, headers=auth_headers(artist))
    assert off.get_json()["data"]["aiDisclosed"] is False
    assert uuid.UUID(off.get_json()["data"]["id"]) == piece.id
