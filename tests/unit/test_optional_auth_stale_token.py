"""`optional_auth` with a token that no longer holds up answers 401, not as a guest.

The app sends its token on every open screen (browse, event detail, feeds). Once the
15-minute access token ran out, those answered as for a guest — not the host, nothing saved,
not going — and the app never refreshed, because only a 401 makes it. No token at all is still
a guest.

Runs without a database: `pytest tests/unit/test_optional_auth_stale_token.py --noconftest`.
"""
from flask import Flask, g, jsonify

from src.middlewares import auth_middleware
from src.shared.utils.app_error import AppError


def _app(monkeypatch, *, payload=None, session_exists=True):
    monkeypatch.setattr(auth_middleware, "verify_access_token", lambda token: payload)

    class _Redis:
        def exists(self, key):
            return session_exists

    monkeypatch.setattr(auth_middleware, "get_redis_client", lambda: _Redis())
    app = Flask(__name__)

    @app.errorhandler(AppError)
    def _error(e):
        return jsonify({"message": str(e)}), e.status_code

    @app.get("/open")
    @auth_middleware.optional_auth
    def open_route():
        user = getattr(g, "user", None)
        return jsonify({"viewer": user["id"] if user else None})

    @app.get("/closed")
    @auth_middleware.auth_required
    def closed_route():
        return jsonify({"viewer": g.user["id"]})

    return app.test_client()


GOOD = {"sub": "u1", "sessionId": "s1"}


def test_no_token_is_a_guest(monkeypatch):
    client = _app(monkeypatch, payload=GOOD)
    response = client.get("/open")
    assert response.status_code == 200
    assert response.get_json() == {"viewer": None}


def test_a_good_token_is_the_viewer(monkeypatch):
    client = _app(monkeypatch, payload=GOOD)
    response = client.get("/open", headers={"Authorization": "Bearer t"})
    assert response.get_json() == {"viewer": "u1"}


def test_an_expired_or_bad_token_is_401_not_a_guest(monkeypatch):
    client = _app(monkeypatch, payload=None)
    assert client.get("/open", headers={"Authorization": "Bearer old"}).status_code == 401
    assert client.get("/closed", headers={"Authorization": "Bearer old"}).status_code == 401


def test_a_token_without_its_claims_is_401(monkeypatch):
    client = _app(monkeypatch, payload={"sub": "u1"})
    assert client.get("/open", headers={"Authorization": "Bearer t"}).status_code == 401


def test_a_token_whose_session_ended_is_401(monkeypatch):
    client = _app(monkeypatch, payload=GOOD, session_exists=False)
    assert client.get("/open", headers={"Authorization": "Bearer t"}).status_code == 401


def test_the_required_routes_are_unchanged(monkeypatch):
    client = _app(monkeypatch, payload=GOOD)
    assert client.get("/closed").status_code == 401
    assert client.get("/closed", headers={"Authorization": "Bearer t"}).get_json() == {"viewer": "u1"}
