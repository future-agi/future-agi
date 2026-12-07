"""Tests for Steps 2.5 & 2.6: cua_endpoint remote connector and raw CDP/VNC refusal."""

from __future__ import annotations

import pytest

from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.services.hosted_harness_gateway import _connector_egress_domains


def _cua_endpoint_payload(
    *,
    endpoint: str = "https://agent.customer.example.com/turn",
    source_kind: str = "remote",
    secret_refs: dict | None = None,
    config: dict | None = None,
    metadata: dict | None = None,
    browser: dict | None = None,
    artifact_level: str = "traces-and-recordings",
):
    payload: dict = {
        "source": {"kind": source_kind, "endpoint": endpoint},
        "agent": {
            "connector": "cua_endpoint",
            "config": config or {},
            "secret_refs": secret_refs if secret_refs is not None else {},
        },
        "scenario_count": 5,
        "artifacts": {"level": artifact_level},
        "metadata": metadata if metadata is not None else {"desktop_environment": True},
    }
    if browser is not None:
        payload["browser"] = browser
    return payload


def _vault_ref(key: str = "tok-1") -> dict:
    return {
        "manager": "platform-vault",
        "key": key,
        "purpose": "target_provider",
    }


def test_cua_endpoint_happy_path_with_optional_single_token() -> None:
    no_secret = HarnessJobCreateSerializer(data=_cua_endpoint_payload())
    assert no_secret.is_valid(), no_secret.errors

    with_token = HarnessJobCreateSerializer(
        data=_cua_endpoint_payload(
            secret_refs={"CUA_ENDPOINT_TOKEN": _vault_ref("cua-tok")},
            metadata={},
            browser={"allowed_sites": ["portal.customer.com"]},
        )
    )
    assert with_token.is_valid(), with_token.errors


@pytest.mark.parametrize(
    "bad_endpoint",
    [
        "http://agent.customer.example.com/turn",
        "https://127.0.0.1/turn",
        "https://10.0.0.5/turn",
        "https://localhost/turn",
        "https://agent.internal/turn",
        "https://agent.local/turn",
    ],
)
def test_cua_endpoint_rejects_non_https_ip_and_internal_hosts(
    bad_endpoint: str,
) -> None:
    ser = HarnessJobCreateSerializer(data=_cua_endpoint_payload(endpoint=bad_endpoint))
    assert not ser.is_valid()
    assert "cua_endpoint_requires_https" in str(ser.errors)


def test_cua_endpoint_rejects_single_label_host() -> None:
    ser = HarnessJobCreateSerializer(
        data=_cua_endpoint_payload(endpoint="https://singlelabel/turn")
    )
    assert not ser.is_valid()
    assert "endpoint" in ser.errors["source"]


def test_cua_endpoint_requires_browser_or_desktop_surface() -> None:
    ser = HarnessJobCreateSerializer(data=_cua_endpoint_payload(metadata={}))
    assert not ser.is_valid()
    assert "cua_endpoint_requires_surface" in str(ser.errors)


def test_cua_endpoint_rejects_multiple_or_wrong_secret_refs() -> None:
    two_refs = HarnessJobCreateSerializer(
        data=_cua_endpoint_payload(
            secret_refs={
                "CUA_ENDPOINT_TOKEN": _vault_ref("tok-1"),
                "EXTRA_KEY": _vault_ref("tok-2"),
            }
        )
    )
    assert not two_refs.is_valid()
    assert "agent" in two_refs.errors

    wrong_alias = HarnessJobCreateSerializer(
        data=_cua_endpoint_payload(secret_refs={"OTHER_TOKEN": _vault_ref("tok-1")})
    )
    assert not wrong_alias.is_valid()
    assert "agent" in wrong_alias.errors


def test_non_cua_endpoint_remote_source_still_refuses_secrets() -> None:
    payload = {
        "source": {"kind": "remote", "endpoint": "https://other.example.com/hook"},
        "agent": {
            "connector": "auto",
            "config": {},
            "secret_refs": {"CUA_ENDPOINT_TOKEN": _vault_ref("tok-1")},
        },
        "scenario_count": 5,
        "artifacts": {"level": "traces-and-recordings"},
        "metadata": {},
    }
    ser = HarnessJobCreateSerializer(data=payload)
    assert not ser.is_valid()
    assert "remote sources must own their target credentials" in str(ser.errors)


def test_cua_endpoint_egress_domains_include_endpoint_hostname() -> None:
    payload = _cua_endpoint_payload(endpoint="https://cua.partner-ai.io:8443/v1/turn")
    domains = _connector_egress_domains(payload, {})
    assert "cua.partner-ai.io" in domains


@pytest.mark.parametrize("raw_mode", ["raw_cdp", "raw_vnc"])
def test_raw_cdp_and_raw_vnc_surface_access_refused(raw_mode: str) -> None:
    ser = HarnessJobCreateSerializer(
        data=_cua_endpoint_payload(config={"surface_access": raw_mode})
    )
    assert not ser.is_valid()
    assert "remote_raw_surface_unsupported" in str(ser.errors)
