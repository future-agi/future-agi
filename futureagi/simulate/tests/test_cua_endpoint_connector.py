"""Tests for Steps 2.5 & 2.6: cua_endpoint remote connector and raw CDP/VNC refusal."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    _connector_egress_domains,
)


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


class _FakeFilesystem:
    def __init__(self) -> None:
        self.uploads: dict[str, bytes] = {}

    def upload_file(self, content: bytes, path: str) -> None:
        self.uploads[path] = content

    def download_file(self, path: str, timeout: int | None = None) -> bytes:
        return b"command-1"


class _FakeProcess:
    def __init__(self) -> None:
        self.exec_calls: list[str] = []
        self.sessions: list[str] = []
        self.session_request = None

    def exec(self, command: str, **kwargs):
        self.exec_calls.append(command)
        return SimpleNamespace(exit_code=0, result="")

    def create_session(self, session_id: str) -> None:
        self.sessions.append(session_id)

    def execute_session_command(self, session_id: str, request):
        self.session_request = request
        return SimpleNamespace(cmd_id="command-1")


class _FakeSandbox:
    def __init__(self) -> None:
        self.id = "sandbox-cua-1"
        self.fs = _FakeFilesystem()
        self.process = _FakeProcess()


class _FakeE2BClient:
    name = "e2b"
    runtime_name = "alk-hosted-v1"
    runtime_digest = "sha256:" + "b" * 64
    max_egress_domains = None
    create_timeout_seconds = 300
    supports_adjustments = True

    def __init__(self) -> None:
        self.sandbox = _FakeSandbox()
        self.params = None

    def create(self, params, **kwargs):
        self.params = params
        return self.sandbox

    def renew_ttl(self, sandbox, ttl_seconds: int) -> None:
        return None

    def get(self, sandbox_id: str, request_timeout: int | None = None):
        return self.sandbox

    def delete(self, sandbox, **kwargs) -> None:
        return None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("surface_key", "metadata", "expect_desktop"),
    [
        (
            "browser",
            {"surface_works_by": "page", "browser_local_world": True},
            False,
        ),
        (
            "desktop",
            {
                "surface_works_by": "screen",
                "browser_local_world": True,
                "desktop_environment": True,
            },
            True,
        ),
    ],
)
def test_cua_endpoint_build_dispatch_payload_preserves_endpoint_surface_and_egress(
    organization,
    settings,
    monkeypatch,
    surface_key: str,
    metadata: dict,
    expect_desktop: bool,
) -> None:
    endpoint = "https://cua.partner-ai.io:8443/v1/turn"
    raw_payload = _cua_endpoint_payload(endpoint=endpoint, metadata=metadata)
    serializer = HarnessJobCreateSerializer(data=raw_payload)
    assert serializer.is_valid(), serializer.errors

    job, _ = create_hosted_job(
        organization,
        serializer.validated_data,
        idempotency_key=f"cua-endpoint-dispatch-{surface_key}",
    )
    client = _FakeE2BClient()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = client.runtime_name
    gateway.snapshot_digest = client.runtime_digest
    settings.HARNESS_ACTORS_ENABLED = False
    settings.HARNESS_ACTORS_SHARE = (0.0, 0.0)
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    settings.LIVEKIT_URL = ""
    settings.LIVEKIT_API_KEY = ""
    settings.LIVEKIT_API_SECRET = ""
    for env_name in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
        monkeypatch.delenv(env_name, raising=False)
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        },
    )

    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=SandboxCapacity(
            "selected",
            6,
            12_288,
            20,
            1,
            snapshot_name=client.runtime_name,
            snapshot_digest=client.runtime_digest,
        ),
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert dispatched["source"]["kind"] == "remote"
    assert dispatched["source"]["endpoint"] == endpoint
    assert dispatched["metadata"]["surface_works_by"] == metadata["surface_works_by"]
    assert dispatched["metadata"]["browser_local_world"] is True
    if expect_desktop:
        assert dispatched["metadata"]["desktop_environment"] is True
    else:
        assert "desktop_environment" not in dispatched["metadata"]
    assert "cua.partner-ai.io" in dispatched["metadata"]["egress_allowed_hosts"]
    assert "cua.partner-ai.io" in client.params.allowed_domains
