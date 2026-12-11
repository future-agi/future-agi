"""Importing tfc.asgi under test settings leaves no instrumentation enabled."""

from __future__ import annotations

import runpy
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from opentelemetry.instrumentation.django import DjangoInstrumentor
from rest_framework.test import APIClient

from tfc import asgi_startup
from tfc.telemetry.instrumentation import uninstrument_all
from tfc.views import health as health_view

ASGI_ENTRYPOINT = Path(__file__).parents[1] / "asgi.py"
PROBE_SQL = "SELECT pg_is_in_recovery(), current_setting('transaction_read_only')"


@pytest.mark.django_db
def test_importing_asgi_under_test_settings_leaves_no_sql_comments(
    monkeypatch, settings
):
    assert settings.ASGI_TELEMETRY_ENABLED is False
    assert not DjangoInstrumentor().is_instrumented_by_opentelemetry

    async def django_app(scope, receive, send):
        pass

    monkeypatch.setattr("django.core.asgi.get_asgi_application", lambda: django_app)
    monkeypatch.setattr(asgi_startup, "warm_http_urlconf", lambda: 0)
    monkeypatch.setattr(asgi_startup, "warm_migration_modules", lambda: 0)

    try:
        runpy.run_path(str(ASGI_ENTRYPOINT))

        assert not DjangoInstrumentor().is_instrumented_by_opentelemetry

        client = APIClient()
        health_view._auth_probe_result.clear()
        with patch.object(health_view, "_AUTH_PROBE_RESULT_SECONDS", 0):
            assert client.get("/health/auth/").status_code == 200
            with CaptureQueriesContext(connection) as captured:
                response = client.get("/health/auth/")

        assert response.status_code == 200
        sql = [query["sql"] for query in captured.captured_queries]
        assert sql == [PROBE_SQL], sql
        assert not any("/*" in statement for statement in sql)
    finally:
        health_view._auth_probe_result.clear()
        if DjangoInstrumentor().is_instrumented_by_opentelemetry:
            uninstrument_all()


def test_import_tfc_asgi_module_under_test_settings_skips_telemetry():
    import tfc.asgi

    assert tfc.asgi._asgi_telemetry_enabled() is False
    assert not DjangoInstrumentor().is_instrumented_by_opentelemetry


def test_asgi_runs_telemetry_outside_test_settings(monkeypatch, settings):
    events: list[tuple[str, ...]] = []

    async def django_app(scope, receive, send):
        pass

    def fake_init(*, component):
        events.append(("init", component))
        return object()

    def fake_instrument():
        events.append(("instrument",))

    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    settings.ASGI_TELEMETRY_ENABLED = True
    settings.TESTING = False
    monkeypatch.setattr("tfc.telemetry.init_telemetry", fake_init)
    monkeypatch.setattr("tfc.telemetry.instrument_for_django", fake_instrument)
    monkeypatch.setattr("django.core.asgi.get_asgi_application", lambda: django_app)
    monkeypatch.setattr(asgi_startup, "warm_http_urlconf", lambda: 0)
    monkeypatch.setattr(asgi_startup, "warm_migration_modules", lambda: 0)

    runpy.run_path(str(ASGI_ENTRYPOINT))

    assert events == [("init", "django-asgi"), ("instrument",)]


def test_asgi_respects_disabled_setting_outside_test_module(monkeypatch, settings):
    events: list[tuple[str, ...]] = []

    async def django_app(scope, receive, send):
        pass

    def fake_init(*, component):
        events.append(("init", component))
        return object()

    def fake_instrument():
        events.append(("instrument",))

    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    settings.ASGI_TELEMETRY_ENABLED = False
    settings.TESTING = False
    monkeypatch.setattr("tfc.telemetry.init_telemetry", fake_init)
    monkeypatch.setattr("tfc.telemetry.instrument_for_django", fake_instrument)
    monkeypatch.setattr("django.core.asgi.get_asgi_application", lambda: django_app)
    monkeypatch.setattr(asgi_startup, "warm_http_urlconf", lambda: 0)
    monkeypatch.setattr(asgi_startup, "warm_migration_modules", lambda: 0)

    runpy.run_path(str(ASGI_ENTRYPOINT))

    assert events == []
