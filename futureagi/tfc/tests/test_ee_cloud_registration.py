"""Unit tests for conditional ee.cloud INSTALLED_APPS registration and
operator startup mutation command allowlisting."""

from __future__ import annotations

import ast
from pathlib import Path

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
)

SETTINGS_PATH = Path(__file__).resolve().parents[1] / "settings" / "settings.py"


def test_operator_startup_mutation_commands_include_reencrypt_and_security_sync():
    for cmd in ("integrations_reencrypt", "sync_v2_security_entitlements"):
        assert cmd in OPERATOR_STARTUP_MUTATION_COMMANDS, (
            f"operator command '{cmd}' must be in OPERATOR_STARTUP_MUTATION_COMMANDS"
        )
        assert cmd not in STARTUP_SAFE_MANAGEMENT_COMMANDS, (
            f"mutating command '{cmd}' must not be startup-safe"
        )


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
