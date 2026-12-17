"""Tests for OME-2013: fail-closed Stripe webhook secret resolution."""

from __future__ import annotations

import pytest
from django.core.exceptions import ImproperlyConfigured

from tfc.settings.stripe_billing import (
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
