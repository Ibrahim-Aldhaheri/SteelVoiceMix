"""Regression tests for GUI settings persistence."""
from gui import settings


def test_load_keeps_mutable_defaults_private():
    first = settings.load()
    second = settings.load()

    settings.add_favourite(first, "game", "Flat")
    assert settings.get_favourites(settings.load(), "game") == ["Flat"]
    assert settings.get_favourites(second, "game") == []
    assert settings.DEFAULTS["eq_favourites"] == {}
