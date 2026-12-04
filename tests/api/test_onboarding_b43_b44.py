"""B43 and B44 (testing fixes #14, #15): sign up finishes with no taste, and keeps every answer
to "What brings you to Studio 3?" with the main one as `role`."""
from tests.factories import make_user


def test_several_answers_kept_and_the_main_one_is_artist(db, client, auth_headers):
    user = make_user(db)
    headers = auth_headers(user)
    res = client.patch("/api/user/me/role", json={"role": "artist", "roles": ["collector", "artist"]},
                       headers=headers)
    assert res.status_code == 200, res.get_json()
    data = res.get_json()["data"]
    assert data["role"] == "artist"
    assert data["roles"] == ["collector", "artist"]
    me = client.get("/api/user/me", headers=headers).get_json()["data"]
    assert (me["role"], me["roles"]) == ("artist", ["collector", "artist"])


def test_an_older_app_sends_one_role(db, client, auth_headers):
    user = make_user(db)
    res = client.patch("/api/user/me/role", json={"role": "collector"}, headers=auth_headers(user))
    assert res.status_code == 200
    assert res.get_json()["data"]["roles"] == ["collector"]


def test_skip_for_now_and_an_unknown_answer(db, client, auth_headers):
    user = make_user(db)
    headers = auth_headers(user)
    res = client.patch("/api/user/me/role", json={"role": "enthusiast", "roles": []}, headers=headers)
    assert res.status_code == 200
    assert (res.get_json()["data"]["role"], res.get_json()["data"]["roles"]) == ("enthusiast", [])
    assert client.patch("/api/user/me/role", json={"roles": ["painter"]}, headers=headers).status_code == 400


def test_sign_up_finishes_with_a_role_and_no_taste(db, client, auth_headers):
    user = make_user(db)
    headers = auth_headers(user)
    assert client.patch("/api/user/me/role", json={"role": "collector", "roles": ["collector"]},
                        headers=headers).status_code == 200
    res = client.post("/api/user/me/onboarding/complete", headers=headers)
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["data"]["onboardingComplete"] is True


def test_sign_up_still_needs_a_role(db, client, auth_headers):
    user = make_user(db, role=None, onboarding_complete=False)
    res = client.post("/api/user/me/onboarding/complete", headers=auth_headers(user))
    assert res.status_code == 400
