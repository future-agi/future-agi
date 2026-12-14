"""DRF DefaultRouter API root views require authentication.

Every app root mounted from a DRF ``DefaultRouter`` refuses anonymous requests
while remaining readable by signed-in callers and leaving public endpoints such
as ``/health/`` unaffected.
"""

from __future__ import annotations

import pytest
from django.urls import URLPattern, URLResolver
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.routers import APIRootView
from rest_framework.test import APIClient
from rest_framework.views import APIView

from tfc import urls as root_urls
from tfc.tests.sign_in import password_sign_in
from tfc.utils.api_root_access import install_api_root_access

QUEUE_UUID = "00000000-0000-0000-0000-000000000000"

# All 9 DefaultRouter() API root endpoints mounted in the project:
# accounts, agent_playground, agentcc, integrations, model_hub (main router
# and queue_items_router), saml2_auth, simulate, and tracer.
# The nested queue_items_router root is reached via its format-suffixed route
# (/.json) because the parent annotation-queues/<pk>/ detail route matches the
# bare slash path first.
API_ROOT_URLS = [
    "/accounts/",
    "/agent-playground/",
    "/agentcc/",
    "/integrations/",
    "/model-hub/",
    f"/model-hub/annotation-queues/{QUEUE_UUID}/.json",
    "/saml2_auth/",
    "/simulate/api/",
    "/tracer/",
]

EXTRA_ANONYMOUS_ROOT_URLS = [
    "/accounts/.json",
    "/tracer/?format=json",
    f"/model-hub/annotation-queues/{QUEUE_UUID}/",
]


def _collect_api_root_patterns(patterns, prefix: str = "") -> list[tuple[str, type]]:
    found: list[tuple[str, type]] = []
    for entry in patterns:
        if isinstance(entry, URLResolver):
            found.extend(
                _collect_api_root_patterns(
                    entry.url_patterns,
                    f"{prefix}{entry.pattern}",
                )
            )
        elif isinstance(entry, URLPattern):
            view_cls = getattr(entry.callback, "cls", None)
            if isinstance(view_cls, type) and issubclass(view_cls, APIRootView):
                found.append((f"{prefix}{entry.pattern}", view_cls))
    return found


@pytest.mark.django_db
class TestAPIRootAccess:
    @pytest.mark.parametrize("url", [*API_ROOT_URLS, *EXTRA_ANONYMOUS_ROOT_URLS])
    def test_anonymous_get_on_api_root_is_rejected(self, url):
        response = APIClient().get(url)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @pytest.mark.parametrize("url", API_ROOT_URLS)
    def test_signed_in_user_reads_api_root(self, user, workspace, url):
        client = password_sign_in(user, workspace)
        response = client.get(url)
        assert response.status_code == status.HTTP_200_OK, response.content
        assert isinstance(response.json(), dict)

    def test_every_mounted_default_router_root_requires_authentication(self):
        root_patterns = _collect_api_root_patterns(root_urls.urlpatterns)
        # Each of the 9 DefaultRouter() instances mounts both the bare root
        # and its format-suffix pattern (18 patterns total).
        assert len(root_patterns) >= 18
        for route, view_cls in root_patterns:
            assert IsAuthenticated in view_cls.permission_classes, (
                f"APIRootView at {route} is missing IsAuthenticated"
            )

    def test_install_is_idempotent_and_preserves_public_health_check(self):
        install_api_root_access()
        install_api_root_access()
        assert APIRootView.permission_classes == (IsAuthenticated,)
        assert IsAuthenticated not in APIView.permission_classes

        response = APIClient().get("/health/")
        assert response.status_code == status.HTTP_200_OK
