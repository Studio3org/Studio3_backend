"""B42 (testing fix #9): each profile photo and cover upload gets its own name, so a second one
never comes back with the first one's URL, and the one it replaces is deleted once the profile
saves the new one. Development storage (no S3) stands in for the bucket."""
import pytest

from src.shared.storage import local_storage
from tests.factories import make_user

BASE = "http://localhost/api/media/local"


@pytest.fixture(autouse=True)
def _local_media(tmp_path, monkeypatch):
    monkeypatch.setattr(local_storage, "UPLOAD_DIR", tmp_path)


def _upload(client, headers, purpose="cover") -> str:
    """Presign and put one photo, as the app does; returns its URL."""
    presigned = client.post("/api/media/presign", json={"purpose": purpose, "contentType": "image/png"},
                            headers=headers)
    assert presigned.status_code == 200, presigned.get_json()
    data = presigned.get_json()["data"]
    put = client.put(data["presignedPutUrl"].replace("http://localhost", ""), data=b"\x89PNG photo",
                     content_type="image/png")
    assert put.status_code == 204
    return data["url"]


def _exists(url: str) -> bool:
    return local_storage.read_local_file(url[len(BASE) + 1:].split("?")[0]) is not None


def test_two_covers_get_two_urls_and_the_replaced_one_is_deleted(db, client, auth_headers):
    user = make_user(db)
    headers = auth_headers(user)
    first = _upload(client, headers)
    second = _upload(client, headers)
    assert first != second, "a new name for every upload"

    # The app adds ?v= (for servers from before); the server takes it as it is.
    saved = client.patch("/api/user/me", json={"coverPhotoUrl": f"{first}?v=1"}, headers=headers)
    assert saved.status_code == 200
    assert saved.get_json()["data"]["coverPhotoUrl"] == f"{first}?v=1"
    assert client.patch("/api/user/me", json={"coverPhotoUrl": f"{second}?v=2"},
                        headers=headers).status_code == 200

    assert not _exists(first), "replaced, so deleted"
    assert _exists(second)
    # Saving the same photo again (a later ?v) keeps it.
    assert client.patch("/api/user/me", json={"coverPhotoUrl": f"{second}?v=3"},
                        headers=headers).status_code == 200
    assert _exists(second)


def test_a_profile_photo_in_sign_up_replaces_the_same_way(db, client, auth_headers):
    user = make_user(db)
    headers = auth_headers(user)
    first, second = _upload(client, headers, "profile"), _upload(client, headers, "profile")
    assert client.post("/api/user/me/onboarding/photos", json={"profilePhotoUrl": first},
                       headers=headers).status_code == 200
    assert client.post("/api/user/me/onboarding/photos", json={"profilePhotoUrl": second},
                       headers=headers).status_code == 200
    assert not _exists(first) and _exists(second)


def test_a_banner_under_the_old_fixed_name_is_never_deleted(db, client, auth_headers):
    """Old events may show it as their cover (event covers once used the banner's file)."""
    user = make_user(db)
    headers = auth_headers(user)
    legacy_key = f"{user.username}/cover/banner.png"
    local_storage.save_local_file(legacy_key, b"\x89PNG old banner")
    legacy = f"{BASE}/{legacy_key}"
    assert client.patch("/api/user/me", json={"coverPhotoUrl": legacy}, headers=headers).status_code == 200

    new = _upload(client, headers)
    assert client.patch("/api/user/me", json={"coverPhotoUrl": new}, headers=headers).status_code == 200
    assert _exists(legacy)
