"""A Scene's like count goes only to the artist who posted it (decided 18 Dec 2026).

Everyone else gets `isLiked` (the heart) and no `likeCount` key at all, on every route that
returns Scenes: the detail, an artist's list, the feed, a collection and the like answer.
"""
from tests.factories import make_user


def _upload(client, headers):
    response = client.post(
        "/api/media/presign", json={"purpose": "post", "contentType": "image/jpeg"}, headers=headers
    )
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]["url"]


def _scene(client, headers):
    response = client.post("/api/posts", json={"mediaUrl": _upload(client, headers)}, headers=headers)
    assert response.status_code == 201, response.get_json()
    return response.get_json()["data"]


def _liked_scene(db, client, auth_headers):
    """An artist's Scene with one like from a fan."""
    artist, fan = make_user(db, seller=True), make_user(db)
    artist_h, fan_h = auth_headers(artist), auth_headers(fan)
    scene = _scene(client, artist_h)
    assert client.post(f"/api/posts/{scene['id']}/like", headers=fan_h).status_code == 200
    return artist, scene, artist_h, fan_h


def test_the_detail_has_the_count_only_for_the_artist(db, client, auth_headers):
    artist, scene, artist_h, fan_h = _liked_scene(db, client, auth_headers)

    mine = client.get(f"/api/posts/{scene['id']}", headers=artist_h).get_json()["data"]
    assert mine["likeCount"] == 1

    theirs = client.get(f"/api/posts/{scene['id']}", headers=fan_h).get_json()["data"]
    assert "likeCount" not in theirs
    assert theirs["isLiked"] is True

    signed_out = client.get(f"/api/posts/{scene['id']}").get_json()["data"]
    assert "likeCount" not in signed_out


def test_an_artists_list_has_the_count_only_for_the_artist(db, client, auth_headers):
    artist, scene, artist_h, fan_h = _liked_scene(db, client, auth_headers)

    mine = client.get(f"/api/users/{artist.username}/posts", headers=artist_h).get_json()["data"]
    assert mine[0]["likeCount"] == 1

    theirs = client.get(f"/api/users/{artist.username}/posts", headers=fan_h).get_json()["data"]
    assert "likeCount" not in theirs[0]
    # The heart: this list didn't say whether you liked a Scene before 18 Dec 2026.
    assert theirs[0]["isLiked"] is True
    assert mine[0]["isLiked"] is False


def test_the_like_answer_has_the_count_only_for_the_artist(db, client, auth_headers):
    artist, scene, artist_h, fan_h = _liked_scene(db, client, auth_headers)

    unliked = client.delete(f"/api/posts/{scene['id']}/like", headers=fan_h).get_json()["data"]
    assert unliked == {"liked": False}
    liked = client.post(f"/api/posts/{scene['id']}/like", headers=fan_h).get_json()["data"]
    assert liked == {"liked": True}

    own = client.post(f"/api/posts/{scene['id']}/like", headers=artist_h).get_json()["data"]
    assert own == {"liked": True, "likeCount": 2}


def test_the_feed_has_no_count_for_others(db, client, auth_headers):
    artist, scene, artist_h, fan_h = _liked_scene(db, client, auth_headers)

    items = client.get("/api/feed/explore", headers=fan_h).get_json()["data"]
    items = items["items"] if isinstance(items, dict) else items
    mine = [i for i in items if i.get("id") == scene["id"]]
    assert mine, "the Scene is in the feed"
    assert "likeCount" not in mine[0]


def test_a_collection_has_no_count_for_others(db, client, auth_headers):
    artist, scene, artist_h, fan_h = _liked_scene(db, client, auth_headers)

    created = client.post("/api/collections", json={"name": "Faves"}, headers=fan_h).get_json()["data"]
    added = client.post(
        f"/api/collections/{created['id']}/items",
        json={"targetType": "post", "targetId": scene["id"]},
        headers=fan_h,
    )
    assert added.status_code in (200, 201), added.get_json()

    detail = client.get(f"/api/collections/{created['id']}", headers=fan_h).get_json()["data"]
    assert detail["items"], detail
    assert "likeCount" not in detail["items"][0]


def test_piece_like_counts_are_unchanged(db, client, auth_headers):
    """Only Scenes changed: a piece's like answer still carries its count."""
    from tests.factories import make_piece

    artist, fan = make_user(db, seller=True), make_user(db)
    piece = make_piece(db, artist)
    liked = client.post(f"/api/pieces/{piece.id}/like", headers=auth_headers(fan)).get_json()["data"]
    assert liked == {"liked": True, "likeCount": 1}
