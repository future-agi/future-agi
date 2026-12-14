"""Regression tests for Sentry release tag resolution from image SERVICE_VERSION."""

from __future__ import annotations

from unittest import mock

import sentry_sdk

from tfc.logging import sentry as sentry_mod


def test_resolve_sentry_release_falls_back_to_service_version(monkeypatch):
    """When only SERVICE_VERSION is set (as in shipped images), release equals it."""
    monkeypatch.delenv("SENTRY_RELEASE", raising=False)
    monkeypatch.delenv("APP_VERSION", raising=False)
    monkeypatch.delenv("FUTURE_AGI_VERSION", raising=False)
    monkeypatch.delenv("GIT_SHA", raising=False)
    monkeypatch.setenv("SERVICE_VERSION", "1.64.2")

    assert sentry_mod._resolve_sentry_release() == "1.64.2"


def test_resolve_sentry_release_precedence_and_empty_fallthrough(monkeypatch):
    """A release version beats the commit SHA; blanks fall through to 'unknown'.

    Precedence (see tfc.logging.sentry._SENTRY_RELEASE_ENV_VARS): SENTRY_RELEASE ->
    APP_VERSION -> FUTURE_AGI_VERSION -> SERVICE_VERSION -> GIT_SHA -> 'unknown'.
    """
    for name in ("SENTRY_RELEASE", "FUTURE_AGI_VERSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_VERSION", "   ")
    monkeypatch.setenv("GIT_SHA", "")
    monkeypatch.setenv("SERVICE_VERSION", "1.64.2")
    assert sentry_mod._resolve_sentry_release() == "1.64.2"

    monkeypatch.setenv("GIT_SHA", "abc1234")
    assert sentry_mod._resolve_sentry_release() == "1.64.2"

    monkeypatch.setenv("SERVICE_VERSION", "")
    assert sentry_mod._resolve_sentry_release() == "abc1234"

    monkeypatch.delenv("SERVICE_VERSION")
    assert sentry_mod._resolve_sentry_release() == "abc1234"

    monkeypatch.setenv("SERVICE_VERSION", "1.64.2")
    assert sentry_mod._resolve_sentry_release() == "1.64.2"

    monkeypatch.setenv("APP_VERSION", "2.0.0")
    assert sentry_mod._resolve_sentry_release() == "2.0.0"

    monkeypatch.delenv("APP_VERSION", raising=False)
    monkeypatch.delenv("GIT_SHA", raising=False)
    monkeypatch.delenv("SERVICE_VERSION", raising=False)
    assert sentry_mod._resolve_sentry_release() == "unknown"


def test_init_sentry_passes_service_version_release(monkeypatch):
    """init_sentry() passes SERVICE_VERSION as release when APP_VERSION and GIT_SHA are unset."""
    monkeypatch.delenv("SENTRY_RELEASE", raising=False)
    monkeypatch.delenv("APP_VERSION", raising=False)
    monkeypatch.delenv("FUTURE_AGI_VERSION", raising=False)
    monkeypatch.delenv("GIT_SHA", raising=False)
    monkeypatch.setenv("SERVICE_VERSION", "1.64.2")
    monkeypatch.setattr(sentry_mod, "SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setattr(sentry_mod, "SENTRY_ENABLED", True)

    with (
        mock.patch.object(sentry_mod, "_initialized_components", set()),
        mock.patch.object(sentry_sdk, "init") as mock_init,
        mock.patch.object(sentry_sdk, "set_tag"),
        mock.patch("sentry_sdk.integrations.logging.ignore_logger"),
    ):
        assert sentry_mod.init_sentry(component="worker") is True

    mock_init.assert_called_once()
    assert mock_init.call_args.kwargs["release"] == "1.64.2"
    assert mock_init.call_args.kwargs["send_default_pii"] is False
