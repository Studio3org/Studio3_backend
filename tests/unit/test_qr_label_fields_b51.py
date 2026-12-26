"""The QR codes list's label facts (BACKEND_CHANGES B51), without a database.

Runs with `pytest tests/unit/test_qr_label_fields_b51.py --noconftest`.
"""
import uuid
from types import SimpleNamespace

from src.modules.events import events_controller


def _piece(**extra):
    return SimpleNamespace(
        title="Bodies in Color", media_url="https://cdn/p.jpg", year_created=2025, medium="Oil",
        mediums=["Oil", "Linen canvas"], dimensions={"width": 24, "height": 36, "unit": "in"}, **extra,
    )


def test_an_entry_has_the_label_facts_and_the_link():
    piece_id = uuid.uuid4()
    entry = SimpleNamespace(piece_id=piece_id, mode="sale", price_cents=350000)
    artist = SimpleNamespace(name="Amara Osei", username="amara")
    out = events_controller.qr_code_entry(entry, _piece(), artist, "https://api.studio-3.co")
    assert out["yearCreated"] == 2025
    # An old piece's "Oil" shows as the list's Painting; one medium now.
    assert (out["medium"], out["mediums"]) == ("Painting", ["Painting"])
    assert out["dimensions"] == {"width": 24, "height": 36, "unit": "in"}
    assert (out["artistName"], out["title"]) == ("Amara Osei", "Bodies in Color")
    assert out["url"] == f"https://api.studio-3.co/share/piece/{piece_id}"


def test_missing_facts_are_null_or_empty_and_a_missing_artist_is_fine():
    entry = SimpleNamespace(piece_id=uuid.uuid4(), mode="featured", price_cents=None)
    bare = SimpleNamespace(title="Untitled", media_url=None, year_created=None, medium=None,
                           mediums=None, dimensions=None)
    out = events_controller.qr_code_entry(entry, bare, None, "https://x")
    assert (out["yearCreated"], out["medium"], out["mediums"], out["dimensions"]) == (None, None, [], None)
    assert (out["artistName"], out["artistUsername"]) == (None, None)


class _Db:
    """`db.get(Model, id)` for the lineup entry: the piece, then its artist."""

    def __init__(self, piece, artist):
        self._by_model = {"Piece": piece, "User": artist}

    def get(self, model, _id):
        return self._by_model.get(model.__name__)


def _entry(**extra):
    return SimpleNamespace(
        id=uuid.uuid4(), piece_id=uuid.uuid4(), mode="featured", price_cents=None, delivery_mode="pickup",
        sort_order=0, approval_status="approved", listing_ended=False, responded_at=None, **extra,
    )


def test_a_lineup_entry_carries_the_label_facts_for_a_saved_events_codes():
    piece = _piece(user_id=uuid.uuid4(), status="active")
    artist = SimpleNamespace(name="Amara Osei", username="amara")
    out = events_controller.lineup_entry_to_dict(_Db(piece, artist), _entry())
    assert out["yearCreated"] == 2025
    # An old piece's "Oil" shows as the list's Painting; one medium now.
    assert (out["medium"], out["mediums"]) == ("Painting", ["Painting"])
    assert out["dimensions"] == {"width": 24, "height": 36, "unit": "in"}
    assert (out["title"], out["artistName"]) == ("Bodies in Color", "Amara Osei")


def test_a_lineup_entry_whose_piece_is_gone_has_no_facts():
    out = events_controller.lineup_entry_to_dict(_Db(None, None), _entry())
    assert (out["yearCreated"], out["medium"], out["mediums"], out["dimensions"]) == (None, None, [], None)
    assert out["title"] is None
