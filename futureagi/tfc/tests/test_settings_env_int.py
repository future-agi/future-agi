"""Ensure empty-string integer environment variables fall back to defaults."""

import pytest

from tfc.settings.settings import _env_int


def test_env_int_treats_unset_and_blank_as_default(monkeypatch):
    monkeypatch.delenv("TEST_SETTINGS_ENV_INT", raising=False)
    assert _env_int("TEST_SETTINGS_ENV_INT", 42) == 42

    monkeypatch.setenv("TEST_SETTINGS_ENV_INT", "")
    assert _env_int("TEST_SETTINGS_ENV_INT", 42) == 42

    monkeypatch.setenv("TEST_SETTINGS_ENV_INT", "   ")
    assert _env_int("TEST_SETTINGS_ENV_INT", 42) == 42


def test_env_int_parses_valid_integers_and_rejects_non_numeric(monkeypatch):
    monkeypatch.setenv("TEST_SETTINGS_ENV_INT", "120")
    assert _env_int("TEST_SETTINGS_ENV_INT", 42) == 120

    monkeypatch.setenv("TEST_SETTINGS_ENV_INT", "-1")
    assert _env_int("TEST_SETTINGS_ENV_INT", 42) == -1

    monkeypatch.setenv("TEST_SETTINGS_ENV_INT", "not-an-int")
    with pytest.raises(ValueError):
        _env_int("TEST_SETTINGS_ENV_INT", 42)
