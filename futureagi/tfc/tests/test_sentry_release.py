"""Tests for Sentry release resolution from runtime and image environment variables."""

from __future__ import annotations

import sentry_sdk

from tfc.logging import sentry


def _clear_release_env(monkeypatch) -> None:
    for var in (
        "SENTRY_RELEASE",
        "APP_VERSION",
        "FUTURE_AGI_VERSION",
        "SERVICE_VERSION",
        "GIT_SHA",
    ):
        monkeypatch.delenv(var, raising=False)


def test_resolve_sentry_release_prefers_explicit_then_image_version_then_git_sha(
    monkeypatch,
):
    _clear_release_env(monkeypatch)
    assert sentry._resolve_sentry_release() == "unknown"

    monkeypatch.setenv("GIT_SHA", "abcdef123456")
    assert sentry._resolve_sentry_release() == "abcdef123456"

    monkeypatch.setenv("SERVICE_VERSION", "v1.42.0")
    assert sentry._resolve_sentry_release() == "v1.42.0"

    monkeypatch.setenv("FUTURE_AGI_VERSION", "v1.43.0")
    assert sentry._resolve_sentry_release() == "v1.43.0"

    monkeypatch.setenv("APP_VERSION", "v1.44.0")
    assert sentry._resolve_sentry_release() == "v1.44.0"

    monkeypatch.setenv("SENTRY_RELEASE", "backend@2026.12.14")
    assert sentry._resolve_sentry_release() == "backend@2026.12.14"


def test_resolve_sentry_release_skips_blank_and_placeholder_values(monkeypatch):
    _clear_release_env(monkeypatch)
    monkeypatch.setenv("APP_VERSION", "   ")
    monkeypatch.setenv("FUTURE_AGI_VERSION", "unknown")
    monkeypatch.setenv("SERVICE_VERSION", "latest")
    monkeypatch.setenv("GIT_SHA", "deadbeef99")
    assert sentry._resolve_sentry_release() == "deadbeef99"


def test_resolve_sentry_release_prefers_concrete_sha_over_dev_default(monkeypatch):
    _clear_release_env(monkeypatch)
    monkeypatch.setenv("SERVICE_VERSION", "dev")
    monkeypatch.setenv("GIT_SHA", "0123456789ab")
    assert sentry._resolve_sentry_release() == "0123456789ab"

    monkeypatch.delenv("GIT_SHA")
    assert sentry._resolve_sentry_release() == "dev"


def test_init_sentry_uses_resolved_service_version_when_app_version_unset(monkeypatch):
    _clear_release_env(monkeypatch)
    monkeypatch.setenv("SERVICE_VERSION", "v2.5.1")
    captured: dict = {}

    def fake_init(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(sentry_sdk, "init", fake_init)
    monkeypatch.setattr(sentry_sdk, "set_tags", lambda *_a, **_kw: None)
    monkeypatch.setattr(sentry_sdk, "set_tag", lambda *_a, **_kw: None)
    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    monkeypatch.setattr(sentry, "SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setattr(sentry, "_initialized_components", set())

    assert sentry.init_sentry(component="temporal") is True
    assert captured["release"] == "v2.5.1"
