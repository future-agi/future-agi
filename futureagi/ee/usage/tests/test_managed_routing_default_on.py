"""Managed routing is on by default in cloud; an explicit false withdraws it.

No real credentials, HTTP requests or wallet writes.
"""

import importlib
from unittest.mock import Mock

import pytest

from ee.usage.services import gateway_llm_client as gateway

UNSET = object()


@pytest.fixture
def configure(monkeypatch):
    def apply(enabled=UNSET, *, mode="cloud", token="fixture-service-token"):
        # The default is on only for a hosted deployment (r2): the explicit
        # marker, not the cloud classifier these tests stub.
        monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
        values = {
            "AGENTCC_INTERNAL_SERVICE_URL": "https://managed.invalid",
            "AGENTCC_INTERNAL_SERVICE_TOKEN": token,
        }
        if enabled is not UNSET:
            values["FI_MANAGED_ROUTING_ENABLED"] = enabled
        monkeypatch.setattr(
            gateway,
            "_get_setting",
            lambda name, default="": values.get(name, default),
        )
        monkeypatch.setattr(gateway, "_deployment_mode", lambda: mode)
        monkeypatch.setattr(gateway, "require_gateway_access", Mock())
        return importlib.import_module("ee.usage.services.managed_routing")

    return apply


def test_unset_switch_is_on_in_cloud(configure):
    assert configure()._off_reason() is None


@pytest.mark.parametrize("value", [None, ""])
def test_empty_switch_counts_as_unset(configure, value):
    assert configure(value)._off_reason() is None


@pytest.mark.parametrize("value", [True, "1", "true", "yes", "on", " TRUE "])
def test_truthy_switch_stays_on(configure, value):
    assert configure(value)._off_reason() is None


@pytest.mark.parametrize("value", [False, 0, "0", "false", "no", "off", " Off "])
def test_explicit_false_withdraws(configure, value):
    assert configure(value)._off_reason() == "disabled"


def test_an_unrecognised_switch_value_stays_off(configure):
    assert configure("maybe")._off_reason() == "disabled"


def test_non_cloud_is_on_by_default_when_configured(configure):
    for mode in ("ee", "oss"):
        assert configure(mode=mode)._off_reason() is None


def test_non_cloud_explicit_false_still_withdraws(configure):
    for mode in ("ee", "oss"):
        assert configure("false", mode=mode)._off_reason() == "disabled"


def test_missing_token_is_unconfigured_by_default(configure):
    assert configure(token="")._off_reason() == "service_unconfigured"


def test_unset_switch_registers_ready_in_cloud(configure, monkeypatch):
    pytest.importorskip("model_hub.services.credit_ledger_port")
    pytest.importorskip("model_hub.services.model_route")
    routing = configure()
    monkeypatch.setattr(routing, "_LEDGER_FACTORY", "unittest.mock:Mock")
    configured = []
    monkeypatch.setattr(
        "model_hub.services.credit_ledger_port.configure_credit_ledger",
        configured.append,
    )
    monkeypatch.setattr(
        "model_hub.services.model_route.set_managed_routing_port", configured.append
    )
    assert routing.register_managed_routing() == "ready"
    assert len(configured) == 2


def test_env_reference_documents_the_switch():
    import tomllib
    from pathlib import Path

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
    assert len(rows) == 1
    text = rows[0]["text"].lower()
    assert "hosted" in rows[0]["default"].lower() and "false" in text
