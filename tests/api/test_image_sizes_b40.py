"""B40: the 480 and 1080 wide versions of uploaded photos, as `imageSizes` next to `data`.

Development and tests have no S3 and no job worker: photos live in the local media folder and
the job runs inline (jobs.dispatch), so the first response queues and makes them, and the
next one returns them."""
import io
from datetime import timedelta

import pytest
from PIL import Image

from src.shared.models.media_size import MediaSize
from src.shared.storage import image_sizes, local_storage
from tests.factories import make_piece, make_user

BASE = "http://localhost/api/media/local"


@pytest.fixture(autouse=True)
def _sizes_on(tmp_path, monkeypatch):
    monkeypatch.setattr(local_storage, "UPLOAD_DIR", tmp_path)
    monkeypatch.setenv("IMAGE_SIZES", "on")


def _store(key: str, width: int, height: int) -> str:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (20, 90, 160)).save(out, "JPEG")
    local_storage.save_local_file(key, out.getvalue())
    return f"{BASE}/{key}"


def _piece_with_photo(db, owner, url):
    piece = make_piece(db, owner)
    piece.media_url = url
    db.commit()
    return piece


def _get(client, piece):
    response = client.get(f"/api/pieces/{piece.id}")
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def test_the_first_response_queues_the_photo_and_the_next_returns_its_sizes(db, client):
    owner = make_user(db, seller=True)
    url = _store(f"{owner.username}/pieces/p1/original.jpg", 1920, 2560)
    piece = _piece_with_photo(db, owner, url)

    first = _get(client, piece)
    assert "imageSizes" not in first, "not made yet when the response was built"

    second = _get(client, piece)
    sizes = second["imageSizes"][url]
    assert sorted(sizes) == ["1080", "480"]
    for width, small_url in sizes.items():
        assert small_url.startswith(f"{url}@{width}-") and small_url.endswith(".jpg")
        served = client.get(small_url.replace("http://localhost", ""))
        assert served.status_code == 200
        assert Image.open(io.BytesIO(served.data)).size == (int(width), round(2560 * int(width) / 1920))

    row = db.get(MediaSize, f"{owner.username}/pieces/p1/original.jpg")
    assert (row.status, row.width, row.height, row.attempts) == ("done", 1920, 2560, 1)


def test_a_photo_480_wide_or_less_has_no_sizes(db, client):
    owner = make_user(db, seller=True)
    url = _store(f"{owner.username}/pieces/p2/original.jpg", 400, 500)
    piece = _piece_with_photo(db, owner, url)

    _get(client, piece)
    assert "imageSizes" not in _get(client, piece)
    assert db.get(MediaSize, f"{owner.username}/pieces/p2/original.jpg").status == "skipped"


def test_a_missing_photo_fails_quietly_and_is_tried_again_later(db, client):
    owner = make_user(db, seller=True)
    key = f"{owner.username}/pieces/p3/original.jpg"
    piece = _piece_with_photo(db, owner, f"{BASE}/{key}")  # never uploaded

    assert _get(client, piece)["data"]["id"] == str(piece.id)
    _get(client, piece)
    row = db.get(MediaSize, key)
    assert (row.status, row.attempts) == ("failed", 1), "not again within ten minutes"

    row.updated_at = row.updated_at - timedelta(minutes=11)
    db.commit()
    _store(key, 1200, 900)  # the upload lands after all
    _get(client, piece)
    db.expire_all()
    assert (db.get(MediaSize, key).status, db.get(MediaSize, key).attempts) == ("done", 2)


def test_a_new_profile_photo_is_made_again(db, client, auth_headers):
    user = make_user(db)
    key = f"{user.username}/profile/avatar.jpg"
    url = _store(key, 1000, 1000)
    headers = auth_headers(user)
    assert client.patch("/api/user/me", json={"profilePhotoUrl": url}, headers=headers).status_code == 200
    client.get("/api/user/me", headers=headers)
    old = db.get(MediaSize, key).sizes["480"]

    _store(key, 2000, 2000)  # a new photo under the same key
    # Forgotten on save, and made again from the new photo (its own response queues it).
    assert client.patch("/api/user/me", json={"profilePhotoUrl": url}, headers=headers).status_code == 200
    db.expire_all()
    row = db.get(MediaSize, key)
    assert (row.width, row.attempts) == (2000, 1)
    assert row.sizes["480"] != old, "a new name for the new photo, so no cache shows the old one"
    me = client.get("/api/user/me", headers=headers).get_json()
    assert me["imageSizes"][url]["480"] == f"{BASE}/{row.sizes['480']}"


def test_off_sends_no_image_sizes(db, client, monkeypatch):
    owner = make_user(db, seller=True)
    piece = _piece_with_photo(db, owner, _store(f"{owner.username}/pieces/p4/original.jpg", 1920, 1080))
    monkeypatch.setenv("IMAGE_SIZES", "off")
    _get(client, piece)
    assert "imageSizes" not in _get(client, piece)
    assert db.get(MediaSize, f"{owner.username}/pieces/p4/original.jpg") is None


def test_the_job_twice_makes_them_once(db):
    owner = make_user(db)
    key = f"{owner.username}/posts/x/original.png"
    _store(key, 1500, 1000)
    image_sizes.make_sizes(key)
    image_sizes.make_sizes(key)
    row = db.get(MediaSize, key)
    assert (row.status, row.attempts, sorted(row.sizes)) == ("done", 1, ["1080", "480"])


def test_the_upload_presign_queues_nothing_so_the_photo_is_made_first_time(db, client, auth_headers):
    """The presign hands out the URL before the file exists: looking it up there queued the
    small versions early, so they failed (no file) and waited 10 minutes to retry. Now the
    first response after the upload makes them, in one attempt."""
    owner = make_user(db, seller=True)
    presigned = client.post("/api/media/presign", headers=auth_headers(owner),
                            json={"purpose": "piece", "contentType": "image/jpeg"})
    assert presigned.status_code == 200, presigned.get_json()
    body = presigned.get_json()
    key = body["data"]["key"]
    assert "imageSizes" not in body
    assert db.get(MediaSize, key) is None, "nothing queued for a photo not uploaded yet"

    url = _store(key, 1920, 2560)  # the upload
    piece = _piece_with_photo(db, owner, url)
    _get(client, piece)
    sizes = _get(client, piece)["imageSizes"][url]

    assert sorted(sizes) == ["1080", "480"]
    db.expire_all()
    row = db.get(MediaSize, key)
    assert (row.status, row.attempts) == ("done", 1)


def test_an_avatar_made_before_the_160_gets_it_and_keeps_its_sizes_meanwhile(db, client):
    """B54: profile photos also get a 160 copy. One made with only 480 and 1080 is made again
    the next time it's shown, and its 480 and 1080 are still returned while that happens."""
    owner = make_user(db, seller=True)
    key = f"{owner.username}/profile/avatar-0123456789ab.jpg"
    url = _store(key, 1200, 1200)
    image_sizes.make_sizes(key)
    row = db.get(MediaSize, key)
    row.sizes = {k: v for k, v in row.sizes.items() if k != "160"}  # as made before B54
    owner.image = url
    db.commit()

    first = client.get(f"/api/user/{owner.username}").get_json()
    assert sorted(first["imageSizes"][url]) == ["1080", "480"], "the old copies, not nothing"

    second = client.get(f"/api/user/{owner.username}").get_json()
    assert sorted(second["imageSizes"][url]) == ["1080", "160", "480"]
