"""Medium, style and materials lists (catalog/piece_terms.py), the endpoint that serves them,
and telling the team about missing terms. No database."""
from collections import Counter
from types import SimpleNamespace

import pytest
from flask import Flask

from src.modules.catalog import catalog_routes, piece_terms, term_requests
from src.shared.moderation.text_filter import is_objectionable


def test_the_lists_are_the_docs():
    assert len(piece_terms.MEDIUMS) == 21
    assert len(piece_terms.STYLES) == 48
    assert piece_terms.MEDIUMS[0] == "Painting" and piece_terms.MEDIUMS[-1] == "Design objects"
    assert piece_terms.STYLES[0] == "Abstract" and piece_terms.STYLES[-1] == "Political and social"
    assert len(piece_terms.MATERIAL_GROUPS) == 17
    for terms in (piece_terms.MEDIUMS, piece_terms.STYLES, [n for n, _ in piece_terms.MATERIALS]):
        counts = Counter(t.lower() for t in terms)
        assert [t for t, n in counts.items() if n > 1] == []


def test_no_listed_term_trips_the_text_filter():
    every = [*piece_terms.MEDIUMS, *piece_terms.STYLES, *(n for n, _ in piece_terms.MATERIALS)]
    assert [t for t in every if is_objectionable(t)] == []


def test_the_endpoint_serves_the_lists_with_groups_kept_but_materials_a_to_z():
    app = Flask(__name__)
    app.register_blueprint(catalog_routes.catalog_bp, url_prefix="/api/catalog")
    response = app.test_client().get("/api/catalog/piece-terms")
    assert response.status_code == 200
    assert "max-age=3600" in response.headers["Cache-Control"]
    data = response.get_json()["data"]
    assert [m["name"] for m in data["mediums"]] == list(piece_terms.MEDIUMS)
    assert [s["name"] for s in data["styles"]] == list(piece_terms.STYLES)
    names = [m["name"] for m in data["materials"]]
    assert names == sorted(names, key=str.lower)
    assert {"name": "Round brush", "group": "Tools"} in data["materials"]
    assert data["limits"] == {"mediums": 1, "styles": 3, "termLength": 60}


def test_old_ids_and_names_map_onto_the_new_terms():
    assert piece_terms.canonical_medium("oil") == "Painting"
    assert piece_terms.canonical_medium("Mixed media") == "Mixed media"
    assert piece_terms.canonical_medium("mixed_media") == "Mixed media"
    assert piece_terms.canonical_medium("charcoal") == "Drawing"
    assert piece_terms.canonical_medium("Fresco painting") is None
    assert piece_terms.canonical_style("surrealist") == "Surrealism"
    assert piece_terms.canonical_style("street") == "Street art"
    assert piece_terms.canonical_style("SELF-PORTRAIT") == "Self-portrait"


def test_a_stored_piece_reads_as_the_lists_name_it():
    assert piece_terms.display_medium("watercolor") == "Painting"
    assert piece_terms.display_medium("Batik") == "Batik"  # unlisted: as stored
    assert piece_terms.display_medium("  ") is None
    assert piece_terms.display_styles(["pop", "Pop art", "Vaporwave"]) == ["Pop art", "Vaporwave"]
    assert piece_terms.display_materials(
        ["Round brush · Princeton", "Round brush · Silver Brush", "Gamsol · Gamblin"]
    ) == ["Round brush", "Gamsol"]


def test_a_medium_filter_finds_old_pieces_too():
    assert piece_terms.stored_medium_keys("Painting") >= {"painting", "oil", "watercolor", "fresco"}
    assert piece_terms.stored_medium_keys("Mixed media") == {"mixed media", "mixed_media"}
    assert piece_terms.stored_medium_keys("Batik") == {"batik"}


def test_only_unlisted_materials_go_to_the_team():
    assert piece_terms.own_materials(["Oil paint", "Hand-ground pigment"]) == ["Hand-ground pigment"]


@pytest.fixture
def sent(monkeypatch):
    mails = []
    import src.shared.notification.email_service as email_service

    monkeypatch.setattr(email_service, "send_email", lambda to, subject, html: mails.append((to, subject, html)))
    return mails


def test_a_missing_term_request_emails_the_team(sent, monkeypatch):
    monkeypatch.setenv("TEAM_EMAIL", "team@example.test")
    term_requests.request_term("style", "Vaporwave", "amara")
    (to, subject, html), = sent
    assert to == "team@example.test"
    assert subject == "Missing style: Vaporwave"
    assert "@amara" in html and "<strong>Vaporwave</strong>" in html


def test_own_materials_are_emailed_once_each(sent, monkeypatch):
    seen = set()

    class _Redis:
        def sadd(self, key, value):
            if value in seen:
                return 0
            seen.add(value)
            return 1

    import src.shared.config.redis_client as redis_client

    monkeypatch.setattr(redis_client, "get_redis_client", lambda: _Redis())
    term_requests.report_own_materials(["Hand-ground pigment"], username="amara", piece_id="p1")
    term_requests.report_own_materials(["hand-ground pigment", "Moss"], username="kofi", piece_id="p2")
    assert [subject for _, subject, _ in sent] == [
        "New material to review: Hand-ground pigment",
        "New material to review: Moss",
    ]


def test_with_redis_down_every_own_material_still_reaches_the_team(sent, monkeypatch):
    import src.shared.config.redis_client as redis_client

    def _down():
        raise ConnectionError("redis down")

    monkeypatch.setattr(redis_client, "get_redis_client", _down)
    term_requests.report_own_materials(["Moss"], username=None, piece_id="p1")
    assert len(sent) == 1 and "@unknown" in sent[0][2]


def _post(monkeypatch, body, user_id="u1"):
    """POST /api/catalog/term-requests with the sign-in check and the rate limit stubbed."""
    import src.middlewares.auth_middleware as auth

    def _signed_in(required):
        from flask import g
        g.user = {"id": user_id, "sessionId": "s"}

    monkeypatch.setattr(auth, "_load_user_from_token", _signed_in)
    monkeypatch.setattr(catalog_routes, "rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(catalog_routes, "_username", lambda _id: "amara")
    app = Flask(__name__)
    app.register_blueprint(catalog_routes.catalog_bp, url_prefix="/api/catalog")

    from src.shared.utils.app_error import AppError

    @app.errorhandler(AppError)
    def _err(e):
        return {"message": e.message}, e.status_code

    return app.test_client().post("/api/catalog/term-requests", json=body)


def test_the_request_endpoint_sends_and_says_thanks(sent, monkeypatch):
    response = _post(monkeypatch, {"list": "medium", "term": "  Bark   painting "})
    assert response.status_code == 202
    assert response.get_json()["message"] == "Thanks. We'll take a look."
    assert sent[0][1] == "Missing medium: Bark painting"


@pytest.mark.parametrize("body", [
    {"list": "colour", "term": "Teal"}, {"list": "style"}, {"list": "style", "term": "   "},
    {"list": "style", "term": "x" * 61},
])
def test_the_request_endpoint_refuses_bad_requests(sent, monkeypatch, body):
    assert _post(monkeypatch, body).status_code == 400
    assert sent == []


def test_an_edit_keeps_a_medium_or_style_the_list_has_since_dropped():
    # A piece saved before the lists keeps its own values on an edit; anything new must be listed.
    assert piece_terms.checked_medium("oil on canvas", None, current="Oil on canvas") == "Oil on canvas"
    assert piece_terms.checked_medium("Painting", None, current="Oil on canvas") == "Painting"
    with pytest.raises(piece_terms.TermError):
        piece_terms.checked_medium("Batik", None, current="Oil on canvas")
    assert piece_terms.checked_styles(["Moody", "abstract"], current=["Moody"]) == ["Moody", "Abstract"]
    with pytest.raises(piece_terms.TermError):
        piece_terms.checked_styles(["Moody"], current=None)


def test_patch_checks_terms_against_the_piece_it_edits():
    from types import SimpleNamespace

    from src.modules.pieces import pieces_controller

    old = SimpleNamespace(medium="Oil on canvas", style_tags=["Moody"])
    out = pieces_controller._apply_details(
        {"medium": "Oil on canvas", "mediums": ["Oil on canvas"], "styleTags": ["Moody", "Abstract"]}, old)
    assert (out["medium"], out["mediums"], out["styleTags"]) == ("Oil on canvas", ["Oil on canvas"], ["Moody", "Abstract"])
    with pytest.raises(Exception):
        pieces_controller._apply_details({"medium": "Oil on canvas"})
