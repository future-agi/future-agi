"""Regression tests for Pricing V2 / ee.cloud management command allowlist (OME-1812)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from django.core.management import get_commands

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    OPERATOR_STARTUP_MUTATION_MODE,
    OPERATOR_STARTUP_SERVICE_TYPE,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
    ModelHubConfig,
    explicit_management_mutation_authorized,
    guarded_management_command,
    operator_startup_mutation_authorized,
)

BILLING_V2_OPERATOR_COMMANDS = frozenset(
    {
        "backfill_usage_summary",
        "create_stripe_products",
        "enable_custom_v2_dimensions",
        "generate_invoices",
        "grandfather_autoreload_consent",
        "ledger_legacy_backfill_repair",
        "mark_internal_billing_exempt",
        "migrate_payg_to_team",
        "migrate_startup_program",
        "notify_expiring_contracts",
        "older_wallet_payments",
        "provision_billing_v2_stripe",
        "reconcile_usage_from_event_log",
        "requeue_set_aside_usage_events",
        "retie_month_invoices",
        "rights_without_security_pack",
        "run_contract_invoicing",
        "start_usage_consumer",
        "sync_v2_retention",
        "update_usage_entries",
    }
)


@pytest.mark.parametrize(
    "command", ["check_billing_v2_env", "audit_custom_pricing_integrity"]
)
def test_read_only_billing_checks_are_startup_safe(command):
    assert command in STARTUP_SAFE_MANAGEMENT_COMMANDS
    assert command not in OPERATOR_STARTUP_MUTATION_COMMANDS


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


_SAMPLE_UUID = "11111111-2222-3333-4444-555555555555"


def test_ledger_legacy_backfill_repair_in_operator_allowlist_only():
    assert "ledger_legacy_backfill_repair" in OPERATOR_STARTUP_MUTATION_COMMANDS
    assert "ledger_legacy_backfill_repair" not in STARTUP_SAFE_MANAGEMENT_COMMANDS


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["-h"],
        ["--help"],
        ["--json"],
        ["--phase", "buckets", "--json"],
        ["--phase", "payment-intents", "--fail-on-skipped"],
        [
            "--phase",
            "all",
            "--org-id",
            _SAMPLE_UUID,
            "--batch-size",
            "100",
            "--limit",
            "500",
            "--lock-timeout-ms",
            "2000",
            "--statement-timeout-ms",
            "10000",
            "--database",
            "default",
            "--json",
        ],
        ["--phase", "buckets", "--cursor", _SAMPLE_UUID],
    ],
)
@pytest.mark.parametrize(
    "environment",
    [
        {"NO_STARTUP_DB_MUTATIONS": "true"},
        {"NO_STARTUP_DB_MUTATIONS": "true", "ENV_TYPE": "production"},
        {"NO_STARTUP_DB_MUTATIONS": "true", "CLOUD_DEPLOYMENT": "US"},
    ],
)
def test_ledger_legacy_backfill_repair_dry_run_admitted_in_mutation_free_startup(
    monkeypatch, options, environment
):
    for key in (
        "SERVICE_TYPE",
        "STARTUP_DB_MUTATION_MODE",
        "ENV_TYPE",
        "CLOUD_DEPLOYMENT",
    ):
        monkeypatch.delenv(key, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    argv = ["manage.py", "ledger_legacy_backfill_repair", *options]
    monkeypatch.setattr(sys, "argv", argv)

    assert guarded_management_command(argv) is None
    ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()


@pytest.mark.parametrize(
    "options",
    [
        ["--apply"],
        ["--apply", "--json"],
        ["--ap"],
        ["--a"],
        ["--apply=true"],
        ["--phase", "invalid"],
        ["--org-id", "not-a-uuid"],
        ["--cursor", "not-a-uuid"],
        ["--batch-size", "-1"],
        ["--database", "--json"],
        ["--unknown-flag"],
        ["--", "--json"],
    ],
)
def test_ledger_legacy_backfill_repair_apply_or_unrecognized_flags_require_operator(
    monkeypatch, options
):
    for key in (
        "SERVICE_TYPE",
        "STARTUP_DB_MUTATION_MODE",
        "ENV_TYPE",
        "CLOUD_DEPLOYMENT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")
    argv = ["manage.py", "ledger_legacy_backfill_repair", *options]
    monkeypatch.setattr(sys, "argv", argv)

    assert guarded_management_command(argv) == "ledger_legacy_backfill_repair"
    with pytest.raises(
        RuntimeError, match="^ledger_legacy_backfill_repair is disabled"
    ):
        ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()


def test_ledger_legacy_backfill_repair_apply_admitted_for_operator_and_local_mode(
    monkeypatch,
):
    argv = ["manage.py", "ledger_legacy_backfill_repair", "--apply", "--json"]
    monkeypatch.setattr(sys, "argv", argv)

    # Hosted operator pair admits --apply through manage.py startup.
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")
    monkeypatch.setenv("SERVICE_TYPE", OPERATOR_STARTUP_SERVICE_TYPE)
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", OPERATOR_STARTUP_MUTATION_MODE)
    assert operator_startup_mutation_authorized(argv) is True
    assert explicit_management_mutation_authorized(argv) is True
    ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()

    # Local explicit migration mode also admits --apply.
    monkeypatch.delenv("SERVICE_TYPE", raising=False)
    monkeypatch.delenv("STARTUP_DB_MUTATION_MODE", raising=False)
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    monkeypatch.setenv("ENV_TYPE", "local")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")
    assert explicit_management_mutation_authorized(argv) is True
    ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()
