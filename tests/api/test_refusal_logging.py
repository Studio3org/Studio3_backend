"""Refused requests log their reason, so a user's "it didn't work" can be read from the logs."""
import logging

from tests.factories import make_user


def test_a_refused_request_logs_why(db, client, auth_headers, caplog):
    user = make_user(db)
    with caplog.at_level(logging.INFO, logger="src.middlewares.error_handler"):
        response = client.post("/api/pieces", json={"title": "No image"}, headers=auth_headers(user))
    assert response.status_code == 400
    refused = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Refused ")]
    assert refused == [f"Refused POST /api/pieces -> 400: {response.get_json()['message']}"]


def test_an_expired_sign_in_stays_quiet(client, caplog):
    with caplog.at_level(logging.INFO, logger="src.middlewares.error_handler"):
        client.get("/api/user/me", headers={"Authorization": "Bearer not-a-token"})
    assert not [r for r in caplog.records if r.getMessage().startswith("Refused ")]
