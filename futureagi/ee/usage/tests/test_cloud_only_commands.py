"""Open/self-hosted builds without ``ee.cloud`` (OME-1660).

The Stripe management commands must stop with a clear cloud-only
``CommandError``, and neither the shippable ``ee.usage`` URLconf nor the
Django admin may accept retention windows that nothing in the build enforces.
"""

from __future__ import annotations

import builtins
import importlib
import sys

import pytest
from django.core.management.base import CommandError

from ee.usage.management.cloud_only import import_stripe_service

STRIPE_COMMANDS = (
    "analyze_billing_liability",
    "backfill_payg_metered_subscriptions",
    "switch_stripe_collection_method",
)


@pytest.fixture
def ee_cloud_absent(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "ee.cloud" or name.startswith("ee.cloud."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return real_import(name, globals, locals, fromlist, level)

    for key in list(sys.modules):
        if key == "ee.cloud" or key.startswith("ee.cloud."):
            monkeypatch.delitem(sys.modules, key, raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)


@pytest.mark.parametrize("command_name", STRIPE_COMMANDS)
def test_stripe_commands_fail_with_cloud_only_message(ee_cloud_absent, command_name):
    module = importlib.import_module(f"ee.usage.management.commands.{command_name}")
    command = module.Command()
    options = {"org_id": "", "dry_run": True, "csv": ""}

    with pytest.raises(CommandError, match="cloud-only") as excinfo:
        command.handle(**options)

    assert command_name in str(excinfo.value)
    assert "ee.cloud" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, ModuleNotFoundError)


def test_import_stripe_service_reraises_unrelated_missing_module(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.startswith("ee.cloud"):
            raise ModuleNotFoundError("No module named 'broken_dep'", name="broken_dep")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    with pytest.raises(ModuleNotFoundError, match="broken_dep"):
        import_stripe_service("analyze_billing_liability")


def test_open_ee_usage_urls_offer_no_retention_settings():
    """Retention enforcement is cloud-only, so open URLs must not set windows."""
    urls = importlib.import_module("ee.usage.urls")

    routes = [str(pattern.pattern) for pattern in urls.urlpatterns]
    assert not [route for route in routes if "retention" in route.lower()]


def _entitlement_form(feature):
    from ee.usage.admin import PlanEntitlementAdminForm

    form = PlanEntitlementAdminForm()
    form.cleaned_data = {"feature": feature, "plan": "free", "value_int": 7}
    return form


@pytest.mark.parametrize("feature", ["retention_traces_days", "retention_logs_days"])
def test_admin_rejects_retention_windows_without_ee_cloud(monkeypatch, feature):
    """Self-host Django admin must not accept a window nothing enforces."""
    from django.core.exceptions import ValidationError

    from ee.usage import admin as usage_admin

    monkeypatch.setattr(usage_admin, "retention_enforcement_available", lambda: False)

    with pytest.raises(ValidationError, match="not enforced in this build"):
        _entitlement_form(feature).clean()


def test_admin_retention_check_uses_cloud_retention_module(monkeypatch):
    from ee.usage import admin as usage_admin

    seen = []
    monkeypatch.setattr(
        "tfc.ee_loader.has_ee", lambda module: seen.append(module) or False
    )
    assert usage_admin.retention_enforcement_available() is False
    assert seen == ["ee.cloud.tasks.retention"]


def test_admin_allows_retention_windows_when_enforced(monkeypatch):
    from ee.usage import admin as usage_admin

    monkeypatch.setattr(usage_admin, "retention_enforcement_available", lambda: True)

    cleaned = _entitlement_form("retention_traces_days").clean()
    assert cleaned["feature"] == "retention_traces_days"


def test_admin_allows_non_retention_entitlements_without_ee_cloud(monkeypatch):
    from ee.usage import admin as usage_admin

    monkeypatch.setattr(usage_admin, "retention_enforcement_available", lambda: False)

    cleaned = _entitlement_form("monitors").clean()
    assert cleaned["feature"] == "monitors"
