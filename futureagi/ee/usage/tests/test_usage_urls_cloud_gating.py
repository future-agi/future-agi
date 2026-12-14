"""ee/usage/urls.py must not shadow the routes ee.cloud.urls serves under usage/.

tfc/urls.py mounts ee.usage.urls at usage/ before ee.cloud.urls, and Django
takes the first match, so the open-app views would answer in place of the
cloud views if both modules kept the same paths.
"""

import importlib
from unittest.mock import patch

from django.apps import apps

import ee.usage.urls as usage_urls

CLOUD_OWNED = {"custom-billing/", "v2/sandbox-entitlement/", "ledger/v1/events/"}
LEDGER_READS = {
    "ledger/v1/balance/",
    "ledger/v1/entries/",
    "ledger/v1/usage/",
    "ledger/v1/invoices/",
    "ledger/v1/workspaces/<str:workspace_id>/usage/",
    "ledger/v1/workspaces/<str:workspace_id>/entries/",
}


def _routes_with(control_plane_installed: bool) -> set[str]:
    real_is_installed = apps.is_installed

    def fake_is_installed(app_name: str) -> bool:
        if app_name == "ee.cloud.control_plane":
            return control_plane_installed
        return real_is_installed(app_name)

    try:
        with patch.object(apps, "is_installed", side_effect=fake_is_installed):
            module = importlib.reload(usage_urls)
            return {str(one.pattern) for one in module.urlpatterns}
    finally:
        importlib.reload(usage_urls)


def test_open_app_serves_every_usage_route_without_ee_cloud():
    routes = _routes_with(control_plane_installed=False)
    assert CLOUD_OWNED <= routes
    assert LEDGER_READS <= routes


def test_cloud_owned_routes_are_left_to_ee_cloud():
    routes = _routes_with(control_plane_installed=True)
    assert not (CLOUD_OWNED & routes)
    # ee.cloud.urls has no ledger read routes, so the open app keeps serving them.
    assert LEDGER_READS <= routes


def test_gated_set_matches_the_module_constant():
    assert set(usage_urls.CLOUD_OWNED_ROUTES) == CLOUD_OWNED
