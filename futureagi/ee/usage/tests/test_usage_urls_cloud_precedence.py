"""On Cloud, ee.cloud's usage views must not be shadowed by the open app's.

tfc/urls.py mounts ee.cloud.urls at usage/ before ee.usage.urls, and Django
takes the first match: a route both serve resolves to the cloud view, and a
route only the open app serves (or an older ee.cloud lacks) still resolves.
"""

import importlib
import sys
import types
from unittest.mock import patch

from django.apps import apps
from django.urls import URLResolver, clear_url_caches, path
from django.urls.resolvers import RegexPattern

import ee.usage.urls as usage_urls
import tfc.urls as tfc_urls
from ee.usage.views.ledger_read import BalanceView
from ee.usage.views.sandbox_entitlement import SandboxEntitlementView


def cloud_sandbox_entitlement(request):  # pragma: no cover - never called
    raise AssertionError


def _fake_cloud_modules(cloud_routes):
    modules = {
        name: types.ModuleType(name)
        for name in (
            "ee.cloud",
            "ee.cloud.urls",
            "ee.cloud.control_plane",
            "ee.cloud.control_plane.urls",
            "ee.cloud.telemetry",
            "ee.cloud.telemetry.urls",
        )
    }
    modules["ee.cloud.urls"].urlpatterns = cloud_routes
    modules["ee.cloud.control_plane.urls"].urlpatterns = []
    modules["ee.cloud.telemetry.urls"].urlpatterns = []
    return modules


def _resolve_on_cloud(url: str, cloud_routes):
    real_is_installed = apps.is_installed

    def is_installed(app_name: str) -> bool:
        if app_name == "ee.cloud.control_plane":
            return True
        return real_is_installed(app_name)

    try:
        with (
            patch.dict(sys.modules, _fake_cloud_modules(cloud_routes)),
            patch.object(apps, "is_installed", side_effect=is_installed),
            patch(
                "tfc.deployment_telemetry.config.is_cloud_deployment",
                return_value=True,
            ),
        ):
            # ee.usage.urls decides at import whether to mount ledger/v1/ (always
            # on Cloud), so re-import it as Cloud before tfc.urls includes it.
            importlib.reload(usage_urls)
            module = importlib.reload(tfc_urls)
            return URLResolver(RegexPattern(r"^/"), module.urlpatterns).resolve(url)
    finally:
        importlib.reload(usage_urls)
        importlib.reload(tfc_urls)
        clear_url_caches()


def test_cloud_view_wins_where_ee_cloud_serves_the_route():
    match = _resolve_on_cloud(
        "/usage/v2/sandbox-entitlement/",
        [path("v2/sandbox-entitlement/", cloud_sandbox_entitlement)],
    )
    assert match.func is cloud_sandbox_entitlement


def test_open_app_view_answers_what_ee_cloud_does_not_serve():
    match = _resolve_on_cloud("/usage/v2/sandbox-entitlement/", [])
    assert match.func.view_class is SandboxEntitlementView
    match = _resolve_on_cloud("/usage/ledger/v1/balance/", [])
    assert match.func.view_class is BalanceView


def test_cloud_view_wins_for_every_route_both_apps_serve():
    for route in ("custom-billing/", "v2/sandbox-entitlement/", "ledger/v1/events/"):
        match = _resolve_on_cloud(
            f"/usage/{route}", [path(route, cloud_sandbox_entitlement)]
        )
        assert match.func is cloud_sandbox_entitlement, route
