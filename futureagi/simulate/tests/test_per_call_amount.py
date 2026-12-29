"""The amount a run reserves per call comes from the billing configuration."""

import pytest

from simulate.services import harness_usage

pytestmark = pytest.mark.requires_ee


def _configured(monkeypatch, **call_type):
    from ee.usage.schemas.billing_config import ApiCallTypeConfig
    from ee.usage.services.config import BillingConfig

    config = BillingConfig._empty()
    config._schema.api_call_types["text_call"] = ApiCallTypeConfig(
        dimension="text_sim_tokens", **call_type
    )
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(BillingConfig, "_instance", config)


def test_the_configured_amount_is_reserved(monkeypatch):
    _configured(monkeypatch, per_call=3)

    assert harness_usage._per_call_amount("text_call") == 3.0
    # Not in the configuration, and a build without ee.
    assert harness_usage._per_call_amount("voice_call") == 1.0
    monkeypatch.setattr(harness_usage, "is_oss", lambda: True)
    assert harness_usage._per_call_amount("text_call") == 1.0


def test_a_call_type_without_a_per_call_amount_reserves_one(monkeypatch):
    _configured(monkeypatch, amount_from="token_count")

    assert harness_usage._per_call_amount("text_call") == 1.0


def test_a_configuration_that_cannot_load_reserves_one(monkeypatch):
    from ee.usage.services.config import BillingConfig, BillingConfigError

    def broken():
        raise BillingConfigError("billing.yaml not found")

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(BillingConfig, "get", broken)

    assert harness_usage._per_call_amount("text_call") == 1.0
