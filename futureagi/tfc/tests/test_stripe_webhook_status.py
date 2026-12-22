"""Unit tests for non-fatal mode-matched Stripe webhook secret checks."""

from __future__ import annotations

from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command

from tfc.settings.stripe_billing import (
    WEBHOOK_SECRET_LIVE,
    WEBHOOK_SECRET_TEST,
    check_stripe_webhook_secret,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("key", "env", "expected_status", "expected_var", "expected_ok"),
    [
        (
            "sk_test_123",
            {WEBHOOK_SECRET_TEST: "whsec_test_secret"},
            "configured",
            WEBHOOK_SECRET_TEST,
            True,
        ),
        (
            "sk_live_123",
            {WEBHOOK_SECRET_LIVE: "whsec_live_secret"},
            "configured",
            WEBHOOK_SECRET_LIVE,
            True,
        ),
        (
            "sk_test_123",
            {WEBHOOK_SECRET_LIVE: "whsec_wrong_mode_only"},
            "missing",
            WEBHOOK_SECRET_TEST,
            False,
        ),
        (
            "sk_live_123",
            {WEBHOOK_SECRET_TEST: "whsec_wrong_mode_only"},
            "missing",
            WEBHOOK_SECRET_LIVE,
            False,
        ),
        (
            "rk_live_123",
            {WEBHOOK_SECRET_LIVE: "   "},
            "missing",
            WEBHOOK_SECRET_LIVE,
            False,
        ),
        ("", {}, "disabled", None, True),
        ("pk_test_123", {}, "invalid", None, False),
    ],
)
def test_check_stripe_webhook_secret_modes_and_never_leaks_values(
    key, env, expected_status, expected_var, expected_ok
):
    result = check_stripe_webhook_secret(key, env)
    assert result["status"] == expected_status
    assert result["env_var"] == expected_var
    assert result["ok"] is expected_ok
    serialized = repr(result)
    assert "whsec_" not in serialized
    assert "sk_test_" not in serialized
    assert "sk_live_" not in serialized
    assert "rk_live_" not in serialized
    if expected_status == "missing":
        assert expected_var in str(result["detail"])


@pytest.mark.parametrize(
    ("key", "env_vars", "expected_lines"),
    [
        (
            "sk_test_secret_value",
            {WEBHOOK_SECRET_TEST: "whsec_test_secret_value"},
            ["stripe=test", "stripe-webhook=configured"],
        ),
        (
            "sk_live_secret_value",
            {WEBHOOK_SECRET_LIVE: "whsec_live_secret_value"},
            ["stripe=live", "stripe-webhook=configured"],
        ),
        (
            "sk_test_secret_value",
            {WEBHOOK_SECRET_LIVE: "whsec_other_mode_only"},
            [
                "stripe=test",
                "stripe-webhook=missing",
                f"stripe-webhook-env={WEBHOOK_SECRET_TEST}",
            ],
        ),
        (
            "sk_live_secret_value",
            {WEBHOOK_SECRET_TEST: "whsec_other_mode_only"},
            [
                "stripe=live",
                "stripe-webhook=missing",
                f"stripe-webhook-env={WEBHOOK_SECRET_LIVE}",
            ],
        ),
        (None, {}, ["stripe=absent", "stripe-webhook=absent"]),
    ],
)
def test_deployment_status_surfaces_stripe_webhook_check_without_leaks(
    monkeypatch, settings, key, env_vars, expected_lines
):
    monkeypatch.delenv(WEBHOOK_SECRET_TEST, raising=False)
    monkeypatch.delenv(WEBHOOK_SECRET_LIVE, raising=False)
    for var_name, var_val in env_vars.items():
        monkeypatch.setenv(var_name, var_val)
    settings.STRIPE_SECRET_KEY = key

    out = StringIO()
    err = StringIO()
    with patch("tfc.views.deployment_mode.get_deployment_mode", return_value="cloud"):
        call_command("deployment_status", stdout=out, stderr=err)

    stdout_text = out.getvalue()
    assert err.getvalue() == ""
    for line in expected_lines:
        assert line in stdout_text.splitlines()
    assert "whsec_" not in stdout_text
    assert "secret_value" not in stdout_text


def test_deployment_status_runs_from_the_command_line():
    """Operators run it as `manage.py deployment_status`, not via call_command."""
    from model_hub.apps import (
        OPERATOR_STARTUP_MUTATION_COMMANDS,
        STARTUP_SAFE_MANAGEMENT_COMMANDS,
        guarded_management_command,
    )

    assert "deployment_status" in STARTUP_SAFE_MANAGEMENT_COMMANDS
    assert "deployment_status" not in OPERATOR_STARTUP_MUTATION_COMMANDS
    assert guarded_management_command(["manage.py", "deployment_status"]) is None
