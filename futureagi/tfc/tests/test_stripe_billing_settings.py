"""Tests for OME-2013: fail-closed Stripe webhook secret resolution."""

from __future__ import annotations

import pytest
from django.core.exceptions import ImproperlyConfigured

from tfc.settings.stripe_billing import (
    reject_stripe_on_self_hosted,
    resolve_stripe_live,
    resolve_stripe_webhook_secret,
)


def test_stripe_webhook_secret_fails_closed_naming_env_var_without_leaking_key():
    test_secret = "sk_test_" + "a" * 24
    assert resolve_stripe_live(test_secret) is False
    with pytest.raises(ImproperlyConfigured) as exc_info:
        resolve_stripe_webhook_secret(
            {"STRIPE_SECRET_KEY": test_secret},
            stripe_live=False,
            stripe_enabled=True,
        )
    msg = str(exc_info.value)
    assert "WEBHOOK_SECRET_TEST" in msg
    assert test_secret not in msg

    live_secret = "sk_live_" + "b" * 24
    assert resolve_stripe_live(live_secret) is True
    with pytest.raises(ImproperlyConfigured) as exc_live:
        resolve_stripe_webhook_secret(
            {"STRIPE_SECRET_KEY": live_secret},
            stripe_live=True,
            stripe_enabled=True,
        )
    assert "WEBHOOK_SECRET_LIVE" in str(exc_live.value)
    assert live_secret not in str(exc_live.value)


def test_stripe_webhook_secret_returns_configured_value_or_refusal_when_disabled():
    wh = "whsec_" + "c" * 24
    secret, configured = resolve_stripe_webhook_secret(
        {"WEBHOOK_SECRET_TEST": wh},
        stripe_live=False,
        stripe_enabled=True,
    )
    assert secret == wh
    assert configured is True

    refusal_secret, refusal_configured = resolve_stripe_webhook_secret(
        {},
        stripe_live=False,
        stripe_enabled=False,
    )
    assert refusal_configured is False
    assert refusal_secret.startswith("fi-unset-refuse-")


def test_self_hosted_refuses_stripe_settings_at_startup_without_leaking_values():
    test_secret = "sk_test_" + "d" * 24
    webhook_secret = "whsec_" + "e" * 24

    with pytest.raises(ImproperlyConfigured) as exc_info:
        reject_stripe_on_self_hosted(
            {
                "STRIPE_SECRET_KEY": test_secret,
                "WEBHOOK_SECRET_TEST": webhook_secret,
            },
            cloud=False,
        )
    msg = str(exc_info.value)
    assert "Future AGI Cloud" in msg
    assert "enterprise license keys and contracts" in msg
    assert "STRIPE_SECRET_KEY" in msg
    assert "WEBHOOK_SECRET_TEST" in msg
    assert test_secret not in msg
    assert webhook_secret not in msg

    with pytest.raises(ImproperlyConfigured) as exc_base:
        reject_stripe_on_self_hosted(
            {"STRIPE_API_BASE": "http://stripe-mock.internal:12111"},
            cloud=False,
        )
    assert "STRIPE_API_BASE" in str(exc_base.value)
    assert "stripe-mock.internal" not in str(exc_base.value)


def test_self_hosted_allows_unset_or_blank_stripe_and_cloud_allows_stripe():
    reject_stripe_on_self_hosted({}, cloud=False)
    reject_stripe_on_self_hosted(
        {"STRIPE_SECRET_KEY": "   ", "WEBHOOK_SECRET_TEST": ""},
        cloud=False,
    )
    reject_stripe_on_self_hosted(
        {
            "STRIPE_SECRET_KEY": "sk_test_" + "f" * 24,
            "WEBHOOK_SECRET_TEST": "whsec_" + "g" * 24,
        },
        cloud=True,
    )


def test_settings_declares_stripe_api_base_and_client_reads_it(settings):
    from tfc.stripe_client import stripe_api_base

    assert hasattr(settings, "STRIPE_API_BASE")
    settings.STRIPE_LIVE = False
    settings.STRIPE_API_BASE = "http://stripe-mock.internal:12111/"
    assert stripe_api_base() == "http://stripe-mock.internal:12111"
    settings.STRIPE_API_BASE = ""
    assert stripe_api_base() is None
