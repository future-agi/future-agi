"""Deployment mode resolution for the shared AgentCC gateway client."""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

from ee.usage.services import gateway_llm_client as client_mod


def _fake_deployment_module(is_cloud: bool) -> ModuleType:
    mod = ModuleType("ee.usage.deployment")
    mod.DeploymentMode = SimpleNamespace(is_cloud=staticmethod(lambda: is_cloud))
    return mod


@pytest.mark.unit
class TestGatewayLlmClientDeploymentMode:
    def test_self_hosted_ee_uses_service_token_even_when_internal_key_is_set(
        self, monkeypatch
    ):
        monkeypatch.setitem(
            sys.modules, "ee.usage.deployment", _fake_deployment_module(False)
        )
        fake_token = SimpleNamespace(
            gateway_url="https://gateway.futureagi.com",
            access_token="ee-service-token",
            is_expired=False,
        )
        env = {
            "EE_LICENSE_KEY": "ee-lic-test",
            "AGENTCC_INTERNAL_API_KEY": "local-dev-only-shared-secret-replace-me",
            "AGENTCC_INTERNAL_URL": "http://agentcc-gateway:8080",
        }
        with (
            patch.object(
                client_mod,
                "_get_setting",
                side_effect=lambda name, default="": env.get(name, default),
            ),
            patch.object(
                client_mod, "_get_ee_service_token", return_value=fake_token
            ) as mock_token,
        ):
            base_url, api_key, mode = client_mod._resolve_gateway_config()

        assert mode == "ee"
        assert base_url == "https://gateway.futureagi.com"
        assert api_key == "ee-service-token"
        mock_token.assert_called_once()

    def test_cloud_deployment_uses_internal_gateway_even_if_license_key_present(
        self, monkeypatch
    ):
        monkeypatch.setitem(
            sys.modules, "ee.usage.deployment", _fake_deployment_module(True)
        )
        env = {
            "EE_LICENSE_KEY": "ee-lic-test",
            "AGENTCC_INTERNAL_API_KEY": "cloud-internal-key",
            "AGENTCC_INTERNAL_URL": "http://agentcc-gateway:8080",
        }
        with patch.object(
            client_mod,
            "_get_setting",
            side_effect=lambda name, default="": env.get(name, default),
        ):
            base_url, api_key, mode = client_mod._resolve_gateway_config()

        assert mode == "cloud"
        assert base_url == "http://agentcc-gateway:8080"
        assert api_key == "cloud-internal-key"

    def test_standalone_internal_key_without_license_preserves_cloud_fallback(
        self, monkeypatch
    ):
        monkeypatch.setitem(
            sys.modules, "ee.usage.deployment", _fake_deployment_module(False)
        )
        env = {
            "AGENTCC_INTERNAL_API_KEY": "internal-key",
        }
        with patch.object(
            client_mod,
            "_get_setting",
            side_effect=lambda name, default="": env.get(name, default),
        ):
            base_url, api_key, mode = client_mod._resolve_gateway_config()

        assert mode == "cloud"
        assert base_url == "http://agentcc-gateway:8080"
        assert api_key == "internal-key"

    def test_oss_deployment_without_license_or_internal_key(self, monkeypatch):
        monkeypatch.setitem(
            sys.modules, "ee.usage.deployment", _fake_deployment_module(False)
        )
        with patch.object(
            client_mod,
            "_get_setting",
            side_effect=lambda name, default="": default,
        ):
            base_url, api_key, mode = client_mod._resolve_gateway_config()

        assert mode == "oss"
        assert base_url == ""
        assert api_key == ""
