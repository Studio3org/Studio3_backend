"""Additional details, and the medium, styles and materials against their lists (pieces_controller,
catalog/piece_terms.py)."""
import pytest

from src.modules.pieces.pieces_controller import _apply_details
from src.shared.utils.app_error import AppError


def test_one_medium_from_the_list_and_mediums_mirrors_it():
    assert _apply_details({"medium": " painting "}) == {"medium": "Painting", "mediums": ["Painting"]}
    # An old app's multi-pick: its first, by its new term.
    assert _apply_details({"mediums": [" Oil ", "Charcoal"]}) == {
        "medium": "Painting", "mediums": ["Painting"],
    }


def test_an_empty_medium_clears_it():
    assert _apply_details({"mediums": []}) == {"medium": None, "mediums": None}
    assert _apply_details({"medium": None}) == {"medium": None, "mediums": None}


def test_up_to_three_listed_styles_and_old_ids_count():
    assert _apply_details({"styleTags": ["pop", "Abstract", "abstract", "Still life"]}) == {
        "styleTags": ["Pop art", "Abstract", "Still life"],
    }


def test_materials_lose_brands_and_keep_the_artists_own():
    assert _apply_details({"materials": ["Oil paint · Winsor & Newton", "round brush", "Hand-ground pigment"]}) == {
        "materials": ["Oil paint", "Round brush", "Hand-ground pigment"],
    }


def test_edition_and_signed():
    assert _apply_details({"edition": " 1 of 1 ", "signed": True}) == {
        "edition": "1 of 1",
        "signed": True,
    }
    assert _apply_details({"edition": "", "signed": None}) == {"edition": None, "signed": None}


def test_absent_keys_change_nothing():
    assert _apply_details({"title": "x"}) == {}


@pytest.mark.parametrize("body", [
    {"mediums": "Oil"}, {"mediums": [3]}, {"medium": "Watercolour on bark"},
    {"styleTags": ["Abstract", "Vaporwave"]}, {"styleTags": ["Abstract", "Cubism", "Naive", "Lowbrow"]},
    {"materials": "Oil paint"}, {"materials": ["x" * 61]},
    {"edition": 5}, {"edition": "x" * 33}, {"signed": "yes"},
])
def test_rejects_bad_values(body):
    with pytest.raises(AppError):
        _apply_details(body)
