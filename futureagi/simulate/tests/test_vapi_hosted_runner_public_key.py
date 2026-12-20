"""Hosted runner Vapi public control key reference and Cloud refusal behavior."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services.hosted_runner import (
    HostedRunnerBuildError,
    _vapi_control_secret_ref,
)


def test_vapi_control_secret_ref_none_when_disabled():
    creds = SimpleNamespace(
        id="cred-1",
        api_secret="",
        config_json={"monitorPlan": {"controlAuthenticationEnabled": False}},
    )
    assert _vapi_control_secret_ref(creds) is None


def test_vapi_control_secret_ref_rejects_non_bool_flag():
    creds = SimpleNamespace(
        id="cred-1",
        api_secret="sec",
        config_json={"monitorPlan": {"controlAuthenticationEnabled": "yes"}},
    )
    with pytest.raises(HostedRunnerBuildError, match="control authentication"):
        _vapi_control_secret_ref(creds)


def test_vapi_control_secret_ref_uses_encrypted_api_secret_on_cloud(settings):
    creds = SimpleNamespace(
        id="cred-2",
        api_secret="encrypted-secret",
        config_json={"monitorPlan": {"controlAuthenticationEnabled": True}},
    )
    settings.CLOUD_DEPLOYMENT = "US"
    ref = _vapi_control_secret_ref(creds)
    assert ref == {
        "key": "VAPI_PUBLIC_API_KEY",
        "manager": "provider_credentials",
        "credential_id": "cred-2",
        "field": "public_api_key",
    }


def test_vapi_control_secret_ref_retains_ref_on_cloud_when_empty_so_activity_refuses(
    settings,
):
    creds = SimpleNamespace(
        id="cred-3",
        api_secret="",
        config_json={"monitorPlan": {"controlAuthenticationEnabled": True}},
    )
    settings.CLOUD_DEPLOYMENT = "US"
    ref = _vapi_control_secret_ref(creds)
    assert ref == {
        "key": "VAPI_PUBLIC_API_KEY",
        "manager": "provider_credentials",
        "credential_id": "cred-3",
        "field": "public_api_key",
    }


def test_vapi_control_secret_ref_returns_none_self_hosted_when_empty(settings):
    creds = SimpleNamespace(
        id="cred-4",
        api_secret="",
        config_json={"monitorPlan": {"controlAuthenticationEnabled": True}},
    )
    settings.CLOUD_DEPLOYMENT = ""
    with patch("simulate.services.hosted_runner.is_cloud_env", return_value=False):
        assert _vapi_control_secret_ref(creds) is None
