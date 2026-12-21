# ruff: noqa: F811 -- shared waitlist fixtures
"""Launch waitlist: Django's SDK ingest paths refuse a gated org's keys.

The Django OTLP HTTP routes are not mounted (fi-collector serves them), so the
HTTP case is the Langfuse ingestion endpoint, which runs both the Langfuse
Basic and the key-pair authenticators.
"""

from __future__ import annotations

import base64
from unittest.mock import MagicMock

import pytest
from django.conf import settings
from django.utils.module_loading import import_string
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIClient

from accounts.tests.waitlist_fixtures import gated_org, waitlist_on  # noqa: F401
from accounts.waitlist.gate import Waitlisted
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

INGESTION_URL = "/api/public/ingestion"


@pytest.fixture(autouse=True)
def _clear_context():
    yield
    clear_workspace_context()


def _enable(key, enabled: bool) -> None:
    key.enabled = enabled
    key.save(update_fields=["enabled"])


def _basic_client(key) -> APIClient:
    token = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Basic {token}")
    return client


def _key_pair_client(key) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _grpc_authenticate(key):
    (path,) = settings.GRPC_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]
    request = MagicMock(spec=[])
    request.method = "GET"
    request.path = "/opentelemetry.proto.collector.trace.v1.TraceService/Export"
    request.headers = {"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key}
    request.GET = {}
    request.META = {}
    return import_string(path)().authenticate(request)


class TestHttpIngest:
    @pytest.mark.parametrize("enabled", [False, True], ids=["disabled", "enabled"])
    @pytest.mark.parametrize("make_client", [_basic_client, _key_pair_client])
    def test_gated_key_is_waitlisted(self, gated_org, enabled, make_client):
        _enable(gated_org.system_key, enabled)
        response = make_client(gated_org.system_key).post(
            INGESTION_URL, {"batch": []}, format="json"
        )
        assert response.status_code == 403
        assert response.data["code"] == "waitlisted"

    def test_env_off_disabled_key_is_refused_as_today(self, gated_org, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        response = _basic_client(gated_org.system_key).post(
            INGESTION_URL, {"batch": []}, format="json"
        )
        assert response.status_code in (401, 403)
        assert response.data["code"] != "waitlisted"


class TestGrpcIngest:
    @pytest.mark.parametrize("enabled", [False, True], ids=["disabled", "enabled"])
    def test_gated_key_is_refused(self, gated_org, enabled):
        _enable(gated_org.system_key, enabled)
        with pytest.raises(Waitlisted):
            _grpc_authenticate(gated_org.system_key)

    def test_env_off_disabled_key_is_refused_as_today(self, gated_org, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        with pytest.raises(AuthenticationFailed, match="API key is disabled"):
            _grpc_authenticate(gated_org.system_key)
