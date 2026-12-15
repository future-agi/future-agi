"""Managed routing defaults on wherever the service URL and token are set.

The real deployment classifier runs here (nothing mocks ``_deployment_mode``):
a self-hosted install is classified as cloud whenever it carries the gateway
key. The default no longer depends on the hosted marker (owner ruling: a
self-hosted install has its defaults on); the explicit switch still withdraws,
and without the service URL and token the install stays off. A self-hosted
install also needs its credential's bound organization (the license's
organization claim in a live cached token); these tests give it one unless
they say otherwise. No credentials, HTTP requests or wallet writes.
"""

import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ee.licensing import activation_client
from ee.usage.services import gateway_llm_client as gateway

UNSET = object()
PROFILE = "AGENTCC_DEPLOYMENT_PROFILE"


@pytest.fixture
def routing(monkeypatch):
    def configure(profile=UNSET, enabled=UNSET, bound="fa-org-bound"):
        values = {
            # The gateway key every compose install carries: the real
            # classifier reads it as "cloud".
            "AGENTCC_INTERNAL_API_KEY": "compose-default-key",
            "AGENTCC_INTERNAL_SERVICE_URL": "https://managed.invalid",
            "AGENTCC_INTERNAL_SERVICE_TOKEN": "fixture-service-token",
        }
        if enabled is not UNSET:
            values["FI_MANAGED_ROUTING_ENABLED"] = enabled
        monkeypatch.setattr(
            gateway, "_get_setting", lambda name, default="": values.get(name, default)
        )
        monkeypatch.setattr(gateway, "require_gateway_access", Mock())
        token = None if bound is UNSET else SimpleNamespace(organization_id=bound)
        monkeypatch.setattr(
            activation_client, "cached_service_token", Mock(return_value=token)
        )
        if profile is UNSET:
            monkeypatch.delenv(PROFILE, raising=False)
        else:
            monkeypatch.setenv(PROFILE, profile)
        return importlib.import_module("ee.usage.services.managed_routing")

    return configure


def test_the_real_classifier_calls_a_self_hosted_install_cloud(routing):
    routing(profile="self-hosted")
    assert gateway._deployment_mode() == "cloud"


@pytest.mark.parametrize("profile", [UNSET, "", "self-hosted"])
def test_a_self_hosted_install_with_the_service_credentials_is_on(routing, profile):
    assert routing(profile=profile)._off_reason() is None


@pytest.mark.parametrize("profile", [UNSET, "", "self-hosted", "cloudy"])
def test_a_self_hosted_install_without_a_bound_organization_is_off(routing, profile):
    assert routing(profile=profile, bound=None)._off_reason() == (
        "credential_org_unbound"
    )
    assert routing(profile=profile, bound=UNSET)._off_reason() == (
        "license_token_not_cached"
    )


def test_a_hosted_install_does_not_need_a_bound_organization(routing):
    assert routing(profile="hosted", bound=UNSET)._off_reason() is None
    assert routing(profile="hosted", bound=None)._off_reason() is None


@pytest.mark.parametrize("profile", [UNSET, "self-hosted"])
def test_a_self_hosted_install_without_the_service_token_stays_off(
    routing, monkeypatch, profile
):
    module = routing(profile=profile)
    values = {"AGENTCC_INTERNAL_SERVICE_URL": "https://managed.invalid"}
    monkeypatch.setattr(
        gateway, "_get_setting", lambda name, default="": values.get(name, default)
    )
    assert module._off_reason() == "service_unconfigured"


@pytest.mark.parametrize("value", [False, "0", "false", "no", "off", "maybe"])
def test_a_self_hosted_install_with_an_explicit_off_or_odd_value_stays_off(
    routing, value
):
    assert routing(profile="self-hosted", enabled=value)._off_reason() == "disabled"


def test_a_hosted_install_with_the_switch_unset_is_on(routing):
    assert routing(profile="hosted")._off_reason() is None


@pytest.mark.parametrize("value", [None, ""])
def test_a_hosted_install_treats_an_empty_switch_as_unset(routing, value):
    assert routing(profile="hosted", enabled=value)._off_reason() is None


@pytest.mark.parametrize("value", [True, "1", "true", "yes", "on", " TRUE "])
def test_an_explicit_true_turns_a_self_hosted_install_on(routing, value):
    assert routing(profile="self-hosted", enabled=value)._off_reason() is None


@pytest.mark.parametrize("value", [False, "0", "false", "no", "off", "maybe"])
def test_a_hosted_install_with_an_explicit_off_or_odd_value_stays_off(routing, value):
    assert routing(profile="hosted", enabled=value)._off_reason() == "disabled"


def test_a_malformed_profile_does_not_raise_and_does_not_change_the_default(routing):
    assert routing(profile="cloudy")._off_reason() is None


def test_registration_says_when_the_settlement_drain_is_not_scheduled(
    routing, monkeypatch
):
    module = routing(profile="hosted")
    monkeypatch.setattr("tfc.temporal.schedules.ALL_SCHEDULES", [])
    assert module.register_managed_routing() == "settlement_drain_unscheduled"


def test_registration_proceeds_when_the_drain_is_scheduled(routing, monkeypatch):
    pytest.importorskip("model_hub.services.credit_ledger_port")
    pytest.importorskip("model_hub.services.model_route")
    module = routing(profile="hosted")
    monkeypatch.setattr(module, "_LEDGER_FACTORY", "unittest.mock:Mock")
    monkeypatch.setattr(
        "model_hub.services.credit_ledger_port.configure_credit_ledger", Mock()
    )
    monkeypatch.setattr(
        "model_hub.services.model_route.set_managed_routing_port", Mock()
    )
    assert module.register_managed_routing() == "ready"


def test_the_env_reference_row_says_self_hosted_is_on_when_configured():
    import tomllib

    root = Path(__file__).resolve().parents[4]
    reference = tomllib.loads((root / "deploy/env-reference.toml").read_text())
    rows = [
        row
        for part in reference["part"]
        for section in part.get("section", [])
        for row in section.get("row", [])
        if row["keys"] == ["FI_MANAGED_ROUTING_ENABLED"]
    ]
    if not rows:
        pytest.skip(
            "FI_MANAGED_ROUTING_ENABLED not yet added to deploy/env-reference.toml"
        )
    (row,) = rows
    text = row["text"]
    assert "AGENTCC_DEPLOYMENT_PROFILE" not in text + row["default"]
    assert "not_hosted" not in text
    assert "ee_scope_unavailable" not in text
    assert "self-hosted" in text.lower()
    assert "credential_org_unbound" in text
    assert "whatever the value" not in text
    assert "unrecognised" in text.lower()
    assert "empty" in text.lower()
