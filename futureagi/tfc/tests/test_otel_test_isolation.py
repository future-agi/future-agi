"""Pytest workers keep OpenTelemetry auto-instrumentation off across ASGI imports.

``tfc.telemetry.config`` defaults ``OTEL_ENABLED`` to ``False`` under
``tfc.settings.test`` (including when an environment passes an empty value) so
test sessions do not activate process-global OTel instrumentors or an OTLP
exporter. As defense in depth, ``saml2_auth.tests.ws_helpers`` also stubs
``tfc.telemetry.init_telemetry`` while importing ``tfc.asgi`` so even an
explicit ``OTEL_ENABLED=true`` run does not install Django's ``SqlCommenter``
middleware (which appends raw ``str`` SQL entries into
``connection.queries_log`` on debug cursors) or psycopg instrumentation onto
the shared worker process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from opentelemetry.instrumentation.django import DjangoInstrumentor
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor

from saml2_auth.tests import ws_helpers

BACKEND = Path(__file__).resolve().parents[2]
_SQLCOMMENTER_MIDDLEWARE = (
    "opentelemetry.instrumentation.django.middleware"
    ".sqlcommenter_middleware.SqlCommenter"
)

_SETTINGS_PROBE = """
import importlib, json

importlib.import_module("tfc.settings.test")
from tfc.telemetry import config, init_telemetry

provider = init_telemetry(component="django-asgi")
print(
    "OTEL_SETTINGS="
    + json.dumps(
        {
            "config_otel": config.OTEL_ENABLED,
            "provider_is_none": provider is None,
        }
    )
)
"""

_OPT_IN_PROBE = """
import importlib, json

importlib.import_module("tfc.settings.test")
from tfc.telemetry import config

print(
    "OTEL_OPT_IN="
    + json.dumps(
        {
            "config_otel": config.OTEL_ENABLED,
        }
    )
)
"""

_NON_TEST_DEFAULT_PROBE = """
import json

from tfc.telemetry import config

print(
    "OTEL_PROD_DEFAULT="
    + json.dumps(
        {
            "config_otel": config.OTEL_ENABLED,
        }
    )
)
"""

_ASGI_HELPER_PROBE = """
import asyncio, json, sys
from unittest.mock import patch

import django
from django.conf import settings
from opentelemetry.instrumentation.django import DjangoInstrumentor
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor

django.setup()

import tfc.telemetry as tfc_telemetry
from saml2_auth.tests import ws_helpers
from tfc import asgi_startup

real_init_telemetry = tfc_telemetry.init_telemetry
asgi_startup.warm_http_urlconf = lambda: 0
asgi_startup.warm_migration_modules = lambda: 0


class _FakeCommunicator:
    def __init__(self, app, path, subprotocols=None):
        self.app = app
        self.path = path
        self.subprotocols = subprotocols

    async def connect(self):
        return True, None


with patch.object(ws_helpers, "WebsocketCommunicator", _FakeCommunicator):
    comm = asyncio.run(ws_helpers.graph_socket("probe-token"))

sqlcommenter = (
    "opentelemetry.instrumentation.django.middleware"
    ".sqlcommenter_middleware.SqlCommenter"
)
print(
    "ASGI_PROBE="
    + json.dumps(
        {
            "loaded_asgi": "tfc.asgi" in sys.modules,
            "callable_app": callable(comm.app),
            "init_telemetry_restored": (
                tfc_telemetry.init_telemetry is real_init_telemetry
            ),
            "django_instrumented": (
                DjangoInstrumentor().is_instrumented_by_opentelemetry
            ),
            "psycopg_instrumented": (
                PsycopgInstrumentor().is_instrumented_by_opentelemetry
            ),
            "sqlcommenter_in_middleware": sqlcommenter in settings.MIDDLEWARE,
        }
    )
)
"""


def _run_probe(
    probe: str,
    marker: str,
    *,
    otel_enabled: str | None,
    settings_module: str = "tfc.settings.test",
) -> dict[str, object]:
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in {"OTEL_ENABLED", "TESTING", "PYTEST_XDIST_WORKER"}
    }
    env["DJANGO_SETTINGS_MODULE"] = settings_module
    if otel_enabled is not None:
        env["OTEL_ENABLED"] = otel_enabled
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    rows = completed.stdout.splitlines()
    line = next(row for row in reversed(rows) if row.startswith(marker))
    return json.loads(line.removeprefix(marker))


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw_value", [None, "", "   "], ids=["unset", "empty", "blank"]
)
def test_test_settings_defaults_otel_enabled_off(raw_value: str | None) -> None:
    result = _run_probe(_SETTINGS_PROBE, "OTEL_SETTINGS=", otel_enabled=raw_value)

    assert result == {
        "config_otel": False,
        "provider_is_none": True,
    }


@pytest.mark.unit
def test_test_settings_keeps_explicit_otel_opt_in() -> None:
    result = _run_probe(_OPT_IN_PROBE, "OTEL_OPT_IN=", otel_enabled="true")

    assert result == {"config_otel": True}


@pytest.mark.unit
def test_non_test_settings_keeps_default_otel_enabled() -> None:
    result = _run_probe(
        _NON_TEST_DEFAULT_PROBE,
        "OTEL_PROD_DEFAULT=",
        otel_enabled=None,
        settings_module="tfc.settings.settings",
    )

    assert result == {"config_otel": True}


@pytest.mark.unit
def test_ws_helper_loads_asgi_without_installing_otel_instrumentors() -> None:
    result = _run_probe(_ASGI_HELPER_PROBE, "ASGI_PROBE=", otel_enabled="true")

    assert result == {
        "loaded_asgi": True,
        "callable_app": True,
        "init_telemetry_restored": True,
        "django_instrumented": False,
        "psycopg_instrumented": False,
        "sqlcommenter_in_middleware": False,
    }


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_captured_queries_stay_dicts_after_asgi_import(auth_client) -> None:
    """Loading ``tfc.asgi`` via ``ws_helpers`` leaves ``captured_queries`` clean."""
    application = ws_helpers._load_asgi_application()
    assert callable(application)
    assert not DjangoInstrumentor().is_instrumented_by_opentelemetry
    assert not PsycopgInstrumentor().is_instrumented_by_opentelemetry
    assert _SQLCOMMENTER_MIDDLEWARE not in settings.MIDDLEWARE

    with CaptureQueriesContext(connection) as captured:
        response = auth_client.get(
            "/tracer/eval-task/list_eval_tasks_with_project_name/",
            {"page_number": 1, "page_size": 5},
        )

    assert response.status_code == 200
    assert captured.captured_queries
    assert all(
        isinstance(entry, dict) and "sql" in entry
        for entry in captured.captured_queries
    )
