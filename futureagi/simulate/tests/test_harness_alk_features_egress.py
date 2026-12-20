from __future__ import annotations

import io
import json
import tarfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings

from simulate.models import HostedHarnessConversationLease, HostedHarnessJob
from simulate.services import hosted_harness_gateway as gateway_module
from simulate.services.harness_alk_features import ALK_FEATURE_SETTINGS
from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.hosted_harness_conversation import ensure_conversation
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    HostedSourceAcquirer,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload as _payload

ALL_OFF_SETTINGS = {
    "HARNESS_ALK_LIVE_SCHEMA_ENABLED": False,
    "HARNESS_ALK_INSTALL_LADDER_ENABLED": False,
    "HARNESS_ALK_OBSERVE_LAUNCH_ENABLED": False,
    "HARNESS_ALK_OBSERVE_REQUEST_SHAPE_ENABLED": False,
    "HARNESS_ALK_FEATURE_ORG_IDS": frozenset(),
}

ALL_ON_SETTINGS = {
    "HARNESS_ALK_LIVE_SCHEMA_ENABLED": True,
    "HARNESS_ALK_INSTALL_LADDER_ENABLED": True,
    "HARNESS_ALK_OBSERVE_LAUNCH_ENABLED": True,
    "HARNESS_ALK_OBSERVE_REQUEST_SHAPE_ENABLED": True,
    "HARNESS_ALK_FEATURE_ORG_IDS": frozenset(),
}


class _FakeFilesystem:
    def __init__(self) -> None:
        self.uploads: dict[str, bytes] = {}

    def upload_file(self, content: bytes, path: str) -> None:
        self.uploads[path] = content

    def download_file(self, path: str, timeout: int | None = None) -> bytes:
        return b"command-1"


class _FakeProcess:
    def exec(self, command: str, **kwargs):
        return SimpleNamespace(exit_code=0, result="")

    def create_session(self, session_id: str) -> None:
        return None

    def execute_session_command(self, session_id: str, request):
        return SimpleNamespace(cmd_id="command-1")


class _FakeSandbox:
    def __init__(self) -> None:
        self.id = "sandbox-1"
        self.fs = _FakeFilesystem()
        self.process = _FakeProcess()


class _FakeE2BClient:
    name = "e2b"
    runtime_name = "alk-hosted-v1"
    runtime_digest = "sha256:" + "c" * 64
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


@pytest.fixture(autouse=True)
def _isolate_egress_env(settings, monkeypatch):
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda conversation_id, _base_url: None,
    )
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_WEBRTC_EGRESS_CIDRS = ["198.51.100.0/24"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False


def _minimal_source_archive() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        content = b"print('hello')\n"
        info = tarfile.TarInfo(name="source/app.py")
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _launch_for_egress(
    organization,
    monkeypatch,
    *,
    idempotency_key: str,
    payload: dict,
):
    job, _ = create_hosted_job(organization, payload, idempotency_key=idempotency_key)
    client = _FakeE2BClient()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        },
    )
    selected_capacity = SandboxCapacity(
        "selected",
        4,
        8192,
        15,
        1,
        snapshot_name="alk-hosted-v1",
        snapshot_digest="sha256:" + "c" * 64,
    )
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")
    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    return client.params, dispatched


@pytest.mark.django_db
@pytest.mark.parametrize("source_kind", ["archive", "remote"])
def test_build_sandbox_egress_domains_and_cidrs_identical_with_all_features_on_vs_off(
    organization, monkeypatch, source_kind: str
):
    def _build_payload() -> dict:
        payload = _payload()
        payload["agent"] = {
            "connector": "livekit",
            "config": {"livekit_url": "wss://lk.example.com"},
            "secret_refs": {},
        }
        if source_kind == "archive":
            payload["source"] = {
                "kind": "archive",
                "object_key": "uploads/agent.tar.gz",
                "sha256": "a" * 64,
            }
        else:
            payload["source"] = {
                "kind": "remote",
                "endpoint": "https://agent.example.com",
                "visibility": "public",
            }
        return payload

    if source_kind == "archive":
        archive_bytes = _minimal_source_archive()
        monkeypatch.setattr(
            HostedSourceAcquirer,
            "acquire",
            lambda self, job: (archive_bytes, "a" * 40),
        )

    with override_settings(**ALL_OFF_SETTINGS):
        spec_off, dispatched_off = _launch_for_egress(
            organization,
            monkeypatch,
            idempotency_key=f"alk-egress-off-{source_kind}",
            payload=_build_payload(),
        )

    with override_settings(**ALL_ON_SETTINGS):
        spec_on, dispatched_on = _launch_for_egress(
            organization,
            monkeypatch,
            idempotency_key=f"alk-egress-on-{source_kind}",
            payload=_build_payload(),
        )

    assert "alk_features" not in dispatched_off["metadata"]
    assert dispatched_on["metadata"]["alk_features"] == dict.fromkeys(
        ALK_FEATURE_SETTINGS, True
    )
    assert spec_on.allowed_domains == spec_off.allowed_domains
    assert spec_on.allowed_cidrs == spec_off.allowed_cidrs
    assert spec_on.allowed_cidrs == ("198.51.100.0/24",)
    assert (
        dispatched_on["metadata"]["egress_allowed_hosts"]
        == dispatched_off["metadata"]["egress_allowed_hosts"]
    )
    if source_kind == "archive":
        assert {"pypi.org", "files.pythonhosted.org"} <= set(spec_on.allowed_domains)


@pytest.mark.django_db
def test_chat_sandbox_egress_domains_identical_with_all_features_on_vs_off(
    organization, monkeypatch
):
    payload = _payload()
    payload["source"] = {
        "kind": "archive",
        "object_key": "uploads/agent.tar.gz",
        "sha256": "a" * 64,
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="alk-chat-egress")
    job.state = HostedHarnessJob.State.COMPLETED
    job.save(update_fields=["state", "updated_at"])
    conversation = ensure_conversation(job)
    archive_bytes = _minimal_source_archive()

    monkeypatch.setattr(gateway_module, "load_workspace_archive", lambda _conv: None)
    monkeypatch.setattr(gateway_module, "_authoring_archive_for", lambda _job: None)
    monkeypatch.setattr(
        HostedSourceAcquirer,
        "acquire",
        lambda _self, _job: (archive_bytes, "a" * 40),
    )
    monkeypatch.setattr(
        gateway_module,
        "_platform_simulator_material",
        lambda: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        },
    )

    def _start_chat() -> tuple:
        HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=conversation
        ).delete()
        client = _FakeE2BClient()
        gateway = object.__new__(HostedHarnessGateway)
        gateway.client = client
        lease = gateway.ensure_conversation_runtime(
            job,
            conversation=conversation,
            endpoint_base_url="https://platform.example.com",
        )
        assert lease is not None
        return client.params, json.loads(client.sandbox.fs.uploads["/work/job.json"])

    with override_settings(**ALL_OFF_SETTINGS):
        spec_off, doc_off = _start_chat()
    with override_settings(**ALL_ON_SETTINGS):
        spec_on, doc_on = _start_chat()

    assert "alk_features" not in doc_off["metadata"]
    assert "alk_features" not in doc_on["metadata"]
    assert spec_on.allowed_domains == spec_off.allowed_domains
    assert spec_on.allowed_cidrs == spec_off.allowed_cidrs
