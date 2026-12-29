"""Regression tests for OME-1812: conditional ee.cloud INSTALLED_APPS
registration and management command allowlisting on Future AGI Cloud."""

from __future__ import annotations

import ast
from pathlib import Path

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
)

SETTINGS_PATH = Path(__file__).resolve().parents[1] / "settings" / "settings.py"

EE_CLOUD_OPERATOR_COMMANDS = (
    "backfill_usage_summary",
    "create_stripe_products",
    "enable_custom_v2_dimensions",
    "generate_invoices",
    "grandfather_autoreload_consent",
    "mark_internal_billing_exempt",
    "migrate_payg_to_team",
    "migrate_startup_program",
    "notify_expiring_contracts",
    "older_wallet_payments",
    "reconcile_usage_from_event_log",
    "requeue_set_aside_usage_events",
    "retie_month_invoices",
    "rights_without_security_pack",
    "start_usage_consumer",
    "sync_v2_retention",
    "sync_v2_security_entitlements",
    "update_usage_entries",
)

EE_CLOUD_STARTUP_SAFE_COMMANDS = (
    "audit_custom_pricing_integrity",
    "check_billing_v2_env",
)

EE_USAGE_BILLING_OPERATOR_COMMANDS = ("ledger_legacy_backfill_repair",)


def test_ee_cloud_operator_commands_are_allowlisted():
    for cmd in EE_CLOUD_OPERATOR_COMMANDS + EE_USAGE_BILLING_OPERATOR_COMMANDS:
        assert cmd in OPERATOR_STARTUP_MUTATION_COMMANDS, (
            f"ee.cloud operator command '{cmd}' must be in "
            "OPERATOR_STARTUP_MUTATION_COMMANDS"
        )
        assert cmd not in STARTUP_SAFE_MANAGEMENT_COMMANDS, (
            f"ee.cloud mutating command '{cmd}' must not be startup-safe"
        )
    for cmd in EE_CLOUD_STARTUP_SAFE_COMMANDS:
        assert cmd in STARTUP_SAFE_MANAGEMENT_COMMANDS


def test_settings_conditionally_registers_ee_cloud_for_cloud_only():
    """Verify settings.py appends 'ee.cloud' only when has_ee('ee.cloud') and
    is_cloud_env() are both true, keeping OSS/Standalone clean when absent."""
    source = SETTINGS_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)

    found_conditional = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test_src = ast.unparse(node.test)
        if "has_ee('ee.cloud')" in test_src and "is_cloud_env()" in test_src:
            body_src = "\n".join(ast.unparse(stmt) for stmt in node.body)
            if "INSTALLED_APPS.append('ee.cloud')" in body_src:
                found_conditional = True
                break

    assert found_conditional, (
        "tfc/settings/settings.py must conditionally register 'ee.cloud' in "
        "INSTALLED_APPS when has_ee('ee.cloud') and is_cloud_env() are true."
    )


def test_oss_installed_apps_never_includes_ee_cloud_when_absent():
    from django.conf import settings

    from tfc.ee_loader import has_ee, is_cloud_env

    if not (has_ee("ee.cloud") and is_cloud_env()):
        assert "ee.cloud" not in settings.INSTALLED_APPS
