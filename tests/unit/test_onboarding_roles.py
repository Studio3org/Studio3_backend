"""B44 (testing fix #15): one or more answers to "What brings you to Studio 3?"."""
import pytest

from src.modules.user.onboarding_roles import main_role, resolve
from src.shared.utils.app_error import AppError


def test_the_main_role_artist_then_collector_else_enthusiast():
    assert main_role(["collector", "artist"]) == "artist"
    assert main_role(["enthusiast", "collector"]) == "collector"
    assert main_role(["enthusiast"]) == "enthusiast"
    assert main_role([]) == "enthusiast"


def test_several_answers_kept_in_order_and_the_main_one_set_by_the_server():
    assert resolve({"role": "collector", "roles": ["collector", "Artist", "collector"]}) == (
        "artist",
        ["collector", "artist"],
    )
    # Whatever `role` says.
    assert resolve({"role": "enthusiast", "roles": ["collector"]}) == ("collector", ["collector"])


def test_an_older_app_sends_role_alone():
    assert resolve({"role": "Artist "}) == ("artist", ["artist"])


def test_skip_for_now_no_answers():
    assert resolve({"role": "enthusiast", "roles": []}) == ("enthusiast", [])
    assert resolve({"roles": []}) == ("enthusiast", [])
    assert resolve({"roles": None}) == ("enthusiast", [])


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"role": "painter"},
        {"roles": ["artist", "painter"]},
        {"roles": "artist"},
        {"roles": [1]},
        {"role": "painter", "roles": []},
    ],
)
def test_refused(body):
    with pytest.raises(AppError):
        resolve(body)
