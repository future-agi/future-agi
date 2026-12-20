from __future__ import annotations

import copy
import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings

from simulate.constants.hosted_harness import protected_evidence_bytes
from simulate.models import HostedHarnessConversationLease, HostedHarnessJob
from simulate.services import hosted_harness_gateway as gateway_module
from simulate.services.harness_alk_features import ALK_FEATURE_SETTINGS
from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.harness_versioning.assembly import certify_job_payload
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.hosted_harness_conversation import ensure_conversation
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    _simulation_mark,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload as _payload

ALL_OFF_SETTINGS = {
    "HARNESS_ALK_LIVE_SCHEMA_ENABLED": False,
    "HARNESS_ALK_INSTALL_LADDER_ENABLED": False,
    "HARNESS_ALK_OBSERVE_LAUNCH_ENABLED": False,
    "HARNESS_ALK_OBSERVE_REQUEST_SHAPE_ENABLED": False,
    "HARNESS_ALK_FEATURE_ORG_IDS": frozenset(),
    "HARNESS_TYPED_QUESTIONS_ENABLED": False,
}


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
    def __init__(self, sandbox_id: str = "sandbox-1") -> None:
        self.id = sandbox_id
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


@pytest.fixture(autouse=True)
def _isolate_gateway_env(settings, monkeypatch):
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda conversation_id, _base_url: None,
    )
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


def _remote_payload(*, extra_metadata: dict | None = None) -> dict:
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    if extra_metadata:
        payload["metadata"] = dict(extra_metadata)
    return payload


def _reset_job_for_relaunch(job: HostedHarnessJob) -> None:
    job.attempts.all().delete()
    job.state = HostedHarnessJob.State.RECEIVED
    job.current_stage = "queued"
    job.current_attempt_number = 0
    job.save(
        update_fields=[
            "state",
            "current_stage",
            "current_attempt_number",
            "updated_at",
        ]
    )


def _launch_job_and_capture(
    job: HostedHarnessJob,
    monkeypatch,
) -> tuple[bytes, dict]:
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
        snapshot_digest="sha256:" + "b" * 64,
    )
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")
    raw = client.sandbox.fs.uploads["/work/job.json"]
    return raw, json.loads(raw)


def _start_chat_sandbox_and_capture(
    job: HostedHarnessJob,
    monkeypatch,
) -> tuple[bytes, dict]:
    conversation = ensure_conversation(job)
    HostedHarnessConversationLease.no_workspace_objects.filter(
        conversation=conversation
    ).delete()
    monkeypatch.setattr(gateway_module, "load_workspace_archive", lambda _conv: None)
    monkeypatch.setattr(gateway_module, "_authoring_archive_for", lambda _job: None)
    monkeypatch.setattr(
        gateway_module.HostedSourceAcquirer,
        "acquire",
        lambda _self, _job: (b"source", None),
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
    client = _FakeE2BClient()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    lease = gateway.ensure_conversation_runtime(
        job,
        conversation=conversation,
        endpoint_base_url="https://platform.example.com",
    )
    assert lease is not None
    raw = client.sandbox.fs.uploads["/work/job.json"]
    return raw, json.loads(raw)


@pytest.mark.django_db
@override_settings(**ALL_OFF_SETTINGS)
def test_dispatch_payload_all_off_matches_pre_change_snapshot_without_alk_features(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization, _remote_payload(), idempotency_key="alk-dispatch-all-off"
    )
    raw, dispatched = _launch_job_and_capture(job, monkeypatch)

    assert "alk_features" not in dispatched["metadata"]
    expected_mark, _ = _simulation_mark(job)
    expected_snapshot = {
        "agent": {"config": {}, "connector": "vapi", "secret_refs": {}},
        "artifacts": {
            "allow_bundle_download": True,
            "level": "full",
            "max_artifact_bytes": job.max_artifact_bytes,
            "protected_evidence_bytes": protected_evidence_bytes(
                job.max_artifact_bytes
            ),
            "retention_days": 30,
        },
        "execution": "hosted",
        "job_id": str(job.id),
        "metadata": {
            "actors": {"enabled": False, "share": [0.0, 0.0]},
            "customer_code_environment": dict(expected_mark),
            "egress_allowed_hosts": [
                "*.vapi.ai",
                "agent.example.com",
                "gateway.example.test",
                "ingest.example.com",
                "platform.example.com",
            ],
            "environment_value_names": [],
            "generic_harness_v1": True,
            "used_scenario_keys": [],
        },
        "retry": {
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "max_infrastructure_attempts": 2,
            "retryable_domains": ["infrastructure", "connectivity"],
        },
        "run_id": str(job.run_id),
        "runtime": {
            "concurrency_weight": 1,
            "cpu_units": 4,
            "isolation": "dedicated_vm",
            "max_duration_seconds": 600,
            "memory_mb": 8192,
            "network_policy": "live",
            "parallelism": 1,
        },
        "scenario_count": 1,
        "schema_version": "futureagi.harness-job.v1",
        "security": {
            "allow_host_runtime_control": False,
            "allow_privileged": False,
            "allowed_egress_domains": ["agent.example.com"],
            "read_only_source": True,
            "untrusted_source": True,
        },
        "seed": 1,
        "source": {
            "endpoint": "https://agent.example.com",
            "kind": "remote",
            "visibility": "public",
        },
    }
    assert dispatched == expected_snapshot
    assert (
        raw
        == json.dumps(expected_snapshot, sort_keys=True, separators=(",", ":")).encode()
    )

    # Mechanical zero-diff check against a patched no-op alk_features().
    _reset_job_for_relaunch(job)
    with patch.object(gateway_module, "alk_features", return_value={}):
        raw_noop, _ = _launch_job_and_capture(job, monkeypatch)
    assert raw == raw_noop


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("feature_name", "setting_name"),
    list(ALK_FEATURE_SETTINGS.items()),
)
def test_dispatch_payload_single_flag_adds_only_that_alk_feature_key(
    organization, monkeypatch, feature_name: str, setting_name: str
):
    job, _ = create_hosted_job(
        organization,
        _remote_payload(),
        idempotency_key=f"alk-dispatch-single-{feature_name}",
    )
    with override_settings(**ALL_OFF_SETTINGS):
        _raw_off, dispatched_off = _launch_job_and_capture(job, monkeypatch)

    _reset_job_for_relaunch(job)
    with override_settings(**{**ALL_OFF_SETTINGS, setting_name: True}):
        _raw_on, dispatched_on = _launch_job_and_capture(job, monkeypatch)

    assert "alk_features" not in dispatched_off["metadata"]
    expected_on = copy.deepcopy(dispatched_off)
    expected_on["metadata"]["alk_features"] = {feature_name: True}
    assert dispatched_on == expected_on
    assert certify_job_payload(dispatched_on, 3)["metadata"]["alk_features"] == {
        feature_name: True
    }
    assert "alk_features" not in certify_job_payload(dispatched_off, 3)["metadata"]


@pytest.mark.django_db
def test_dispatch_payload_org_allowlist_and_spoofed_metadata_protection(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization,
        _remote_payload(),
        idempotency_key="alk-dispatch-allowlist-protection",
    )
    with override_settings(**ALL_OFF_SETTINGS):
        raw_clean_off, _ = _launch_job_and_capture(job, monkeypatch)

    # Spoofed alk_features in stored job payload must never reach job.json.
    _reset_job_for_relaunch(job)
    spoofed_payload = copy.deepcopy(job.payload)
    spoofed_payload["metadata"] = {
        **(spoofed_payload.get("metadata") or {}),
        "alk_features": {"live_schema": True},
    }
    job.payload = spoofed_payload
    job.save(update_fields=["payload", "updated_at"])
    with override_settings(**ALL_OFF_SETTINGS):
        raw_spoofed_off, dispatched_spoofed_off = _launch_job_and_capture(
            job, monkeypatch
        )
    assert raw_spoofed_off == raw_clean_off
    assert "alk_features" not in dispatched_spoofed_off["metadata"]

    # Non-allowlisted org produces byte-identical job.json with no alk_features key.
    _reset_job_for_relaunch(job)
    with override_settings(
        **{
            **ALL_OFF_SETTINGS,
            "HARNESS_ALK_LIVE_SCHEMA_ENABLED": True,
            "HARNESS_ALK_FEATURE_ORG_IDS": frozenset({str(uuid.uuid4())}),
        }
    ):
        raw_excluded, dispatched_excluded = _launch_job_and_capture(job, monkeypatch)
    assert raw_excluded == raw_clean_off
    assert "alk_features" not in dispatched_excluded["metadata"]

    # Allowlisted org receives only platform-enabled flags, ignoring spoofed payload keys.
    _reset_job_for_relaunch(job)
    spoofed_payload["metadata"]["alk_features"] = {"install_ladder": True}
    job.payload = spoofed_payload
    job.save(update_fields=["payload", "updated_at"])
    with override_settings(
        **{
            **ALL_OFF_SETTINGS,
            "HARNESS_ALK_LIVE_SCHEMA_ENABLED": True,
            "HARNESS_ALK_FEATURE_ORG_IDS": frozenset({str(organization.id)}),
        }
    ):
        _raw_included, dispatched_included = _launch_job_and_capture(job, monkeypatch)
    assert dispatched_included["metadata"]["alk_features"] == {"live_schema": True}


@pytest.mark.django_db
def test_chat_sandbox_dispatch_never_receives_alk_features_and_strips_spoofed_key(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization,
        _remote_payload(),
        idempotency_key="alk-chat-dispatch",
    )
    job.state = HostedHarnessJob.State.COMPLETED
    job.save(update_fields=["state", "updated_at"])

    with override_settings(**ALL_OFF_SETTINGS):
        raw_off, doc_off = _start_chat_sandbox_and_capture(job, monkeypatch)
    assert "alk_features" not in doc_off["metadata"]

    # Spoofed metadata in job.payload is stripped and byte-identical when flags are off.
    spoofed_payload = copy.deepcopy(job.payload)
    spoofed_payload["metadata"] = {
        **(spoofed_payload.get("metadata") or {}),
        "alk_features": {"live_schema": True},
    }
    job.payload = spoofed_payload
    job.save(update_fields=["payload", "updated_at"])
    with override_settings(**ALL_OFF_SETTINGS):
        raw_spoofed, doc_spoofed = _start_chat_sandbox_and_capture(job, monkeypatch)
    assert raw_spoofed == raw_off
    assert "alk_features" not in doc_spoofed["metadata"]

    # Standalone unisolated chat sandboxes never run with PER_USER harness=True isolation,
    # so even with all ALK feature flags enabled for this org, alk_features is never injected.
    with override_settings(
        **{
            **ALL_OFF_SETTINGS,
            "HARNESS_ALK_LIVE_SCHEMA_ENABLED": True,
            "HARNESS_ALK_INSTALL_LADDER_ENABLED": True,
            "HARNESS_ALK_OBSERVE_LAUNCH_ENABLED": True,
            "HARNESS_ALK_OBSERVE_REQUEST_SHAPE_ENABLED": True,
            "HARNESS_ALK_FEATURE_ORG_IDS": frozenset({str(organization.id)}),
        }
    ):
        raw_all_on, doc_all_on = _start_chat_sandbox_and_capture(job, monkeypatch)
    assert raw_all_on == raw_off
    assert "alk_features" not in doc_all_on["metadata"]
