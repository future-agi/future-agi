"""Regression tests for Pricing V2 / ee.cloud management command allowlist (OME-1812)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from django.core.management import get_commands

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    OPERATOR_STARTUP_MUTATION_MODE,
    OPERATOR_STARTUP_SERVICE_TYPE,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
    operator_startup_mutation_authorized,
)

BILLING_V2_OPERATOR_COMMANDS = frozenset(
    {
        "backfill_usage_summary",
        "create_stripe_products",
        "generate_invoices",
        "grandfather_autoreload_consent",
        "provision_billing_v2_stripe",
        "reconcile_usage_from_event_log",
        "run_contract_invoicing",
        "start_usage_consumer",
        "sync_v2_retention",
        "update_usage_entries",
    }
)


def test_check_billing_v2_env_is_startup_safe():
    assert "check_billing_v2_env" in STARTUP_SAFE_MANAGEMENT_COMMANDS
    assert "check_billing_v2_env" not in OPERATOR_STARTUP_MUTATION_COMMANDS


def test_billing_v2_operator_commands_are_allowlisted(monkeypatch):
    assert BILLING_V2_OPERATOR_COMMANDS.issubset(OPERATOR_STARTUP_MUTATION_COMMANDS)

    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", OPERATOR_STARTUP_MUTATION_MODE)
    monkeypatch.setenv("SERVICE_TYPE", OPERATOR_STARTUP_SERVICE_TYPE)
    for command_name in sorted(BILLING_V2_OPERATOR_COMMANDS):
        assert operator_startup_mutation_authorized(["manage.py", command_name]) is True


@pytest.mark.skipif(
    importlib.util.find_spec("ee.cloud") is None,
    reason="ee.cloud package is only present in cloud/EE checkouts",
)
def test_cloud_billing_management_commands_discoverable(monkeypatch):
    from django.conf import settings as django_settings
    from django.test import override_settings

    monkeypatch.setenv("CLOUD_DEPLOYMENT", "US")
    cloud_cmd_dir = (
        Path(importlib.util.find_spec("ee.cloud").submodule_search_locations[0])
        / "management"
        / "commands"
    )
    if not cloud_cmd_dir.is_dir():
        pytest.skip("ee.cloud has no management/commands directory in this checkout")

    expected_names = {
        p.stem
        for p in cloud_cmd_dir.glob("*.py")
        if p.stem != "__init__" and not p.stem.startswith("_")
    }
    installed_apps = list(django_settings.INSTALLED_APPS)
    if "ee.cloud" not in installed_apps:
        installed_apps.append("ee.cloud")

    with override_settings(INSTALLED_APPS=installed_apps):
        get_commands.cache_clear()
        try:
            discovered = get_commands()
            for cmd in sorted(expected_names):
                assert discovered.get(cmd) == "ee.cloud"
                assert (
                    cmd in STARTUP_SAFE_MANAGEMENT_COMMANDS
                    or cmd in OPERATOR_STARTUP_MUTATION_COMMANDS
                ), (
                    f"ee.cloud command {cmd!r} is missing from model_hub/apps.py allowlist"
                )
        finally:
            get_commands.cache_clear()
