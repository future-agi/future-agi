"""Hosted run log redaction preserves values from every secret source even when
customer and platform maps share environment variable names.
"""

from __future__ import annotations

import gzip
import json
from types import SimpleNamespace
from typing import Any

import pytest

from simulate.models import HostedHarnessSecret
from simulate.services.harness_credentials import encode_credential_file
from simulate.services.harness_provider import serialize_job
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.services.hosted_harness_diagnostics import (
    cached_attempt_redaction_values,
    forget_attempt_redaction_values,
    poll_sandbox_diagnostics,
    redaction_values,
)
from simulate.services.hosted_harness_gateway import (
    _ENTRYPOINT_SESSION,
    HostedHarnessGateway,
    HostedSourceAcquirer,
)
from simulate.services.hosted_sandbox import SandboxNotFoundError
from simulate.services.rl_runs import POLICY_SECRET_ALIAS
from simulate.tests.hosted_job_payloads import hosted_job_payload as _payload

_GATEWAY = "simulate.services.hosted_harness_gateway"


class _Filesystem:
    def __init__(self) -> None:
        self.uploads: dict[str, bytes] = {}

    def upload_file(self, content: bytes, path: str) -> None:
        self.uploads[path] = content

    def download_file(self, path: str, timeout: int | None = None) -> bytes:
        if path == "/run/futureagi/entrypoint-command-id":
            return b"command-1"
        raise FileNotFoundError(path)


class _Process:
    def __init__(self) -> None:
        self.command_exit_code: int | None = None
        self.command_status: str = "running"
        self.entrypoint_output: str = ""
        self.process_output: str = ""

    def exec(self, command: str, **kwargs: Any) -> SimpleNamespace:
        result = self.process_output if "find /work/authoring" in command else ""
        return SimpleNamespace(exit_code=0, result=result)

    def create_session(self, session_id: str) -> None:
        return None

    def execute_session_command(self, session_id: str, request: Any) -> SimpleNamespace:
        return SimpleNamespace(cmd_id="command-1")

    def get_session_command(
        self, session_id: str, command_id: str, request_timeout: int | None = None
    ) -> SimpleNamespace:
        return SimpleNamespace(
            exit_code=self.command_exit_code,
            status=self.command_status,
        )

    def get_session_command_logs(
        self, session_id: str, command_id: str, request_timeout: int | None = None
    ) -> SimpleNamespace:
        return SimpleNamespace(output=self.entrypoint_output)


class _Sandbox:
    def __init__(self) -> None:
        self.id = "sandbox-1"
        self.fs = _Filesystem()
        self.process = _Process()


class _FakeProvider:
    name = "daytona"
    runtime_name = "alk-hosted-v1"
    runtime_digest = ""
    max_egress_domains = 20
    create_timeout_seconds = 300
    supports_adjustments = True

    def __init__(self) -> None:
        self.sandbox = _Sandbox()
        self.deleted = False

    def create(self, params: Any, **kwargs: Any) -> _Sandbox:
        return self.sandbox

    def renew_ttl(self, sandbox: Any, ttl_seconds: int) -> None:
        return None

    def get(self, sandbox_id: str, request_timeout: int | None = None) -> _Sandbox:
        if self.deleted:
            raise SandboxNotFoundError(sandbox_id, status_code=404)
        return self.sandbox

    def delete(self, sandbox: Any, **kwargs: Any) -> None:
        self.deleted = True


def _store_vault_secret(organization, key: str, value: str) -> dict[str, str]:
    HostedHarnessSecret.no_workspace_objects.create(
        organization=organization,
        name=key,
        version="1",
        encrypted_value=value,
    )
    return {
        "manager": "platform-vault",
        "key": key,
        "version": "1",
        "purpose": "target_provider",
    }


def _install_memory_storage(monkeypatch) -> list[bytes]:
    uploaded: list[bytes] = []

    class _Storage:
        def put_object(self, **kwargs: Any) -> None:
            uploaded.append(kwargs["data"].read())

    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _Storage(),
    )
    return uploaded


def _prepare_launch_gateway(
    monkeypatch, settings, simulator_values: dict[str, str]
) -> tuple[HostedHarnessGateway, _FakeProvider]:
    settings.ALK_HOSTED_BUILDER_SESSION = False
    provider = _FakeProvider()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = provider
    monkeypatch.setattr(HostedSourceAcquirer, "acquire", lambda *_: (b"archive", ""))
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        lambda: dict(simulator_values),
    )
    return gateway, provider


@pytest.mark.django_db
def test_launch_caches_customer_and_platform_livekit_secrets_and_masks_diagnostics(
    organization, settings, monkeypatch
):
    cust_url = "wss://cust.livekit.cloud"
    cust_key = "cust-key-0001"
    cust_secret = "cust-secret-0001"
    plat_url = "wss://plat.livekit.cloud"
    plat_key = "plat-key-0001"
    plat_secret = "plat-secret-0001"

    monkeypatch.setenv("LIVEKIT_URL", plat_url)
    monkeypatch.setenv("LIVEKIT_API_KEY", plat_key)
    monkeypatch.setenv("LIVEKIT_API_SECRET", plat_secret)
    settings.LIVEKIT_URL = plat_url
    settings.LIVEKIT_API_KEY = plat_key
    settings.LIVEKIT_API_SECRET = plat_secret

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {
        "connector": "vapi",
        "config": {},
        "secret_refs": {
            "LIVEKIT_URL": _store_vault_secret(organization, "lk-url-1", cust_url),
            "LIVEKIT_API_KEY": _store_vault_secret(organization, "lk-key-1", cust_key),
            "LIVEKIT_API_SECRET": _store_vault_secret(
                organization, "lk-secret-1", cust_secret
            ),
        },
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="redaction-livekit-telephony"
    )
    gateway, provider = _prepare_launch_gateway(
        monkeypatch,
        settings,
        {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key-0001",
        },
    )

    attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    try:
        cached = cached_attempt_redaction_values(attempt.id)
        assert cached is not None
        assert {cust_key, cust_secret, plat_key, plat_secret} <= set(cached)

        uploaded = _install_memory_storage(monkeypatch)
        provider.sandbox.process.process_output = (
            f"connecting wss://x.livekit.cloud {cust_key} {cust_secret} "
            f"{plat_key} {plat_secret}"
        )
        capture = poll_sandbox_diagnostics(
            attempt,
            provider.sandbox,
            session_id=_ENTRYPOINT_SESSION,
            command_id="command-1",
            command=SimpleNamespace(exit_code=None, status="running"),
            final=False,
            secret_values=cached,
        )

        snapshot = json.loads(gzip.decompress(uploaded[-1]))
        for value in (cust_key, cust_secret, plat_key, plat_secret):
            assert value not in capture.process_logs
            assert value not in snapshot["process_logs"]
        assert "[REDACTED]" in capture.process_logs
        assert "[REDACTED]" in snapshot["process_logs"]
    finally:
        forget_attempt_redaction_values(attempt.id)


@pytest.mark.django_db
def test_launch_and_guest_crash_reconcile_mask_colliding_livekit_secrets_in_status(
    organization, settings, monkeypatch
):
    cust_url = "wss://cust2.livekit.cloud"
    cust_key = "cust-key-0002"
    cust_secret = "cust-secret-0002"
    plat_key = "plat-key-0002"
    plat_secret = "plat-secret-0002"

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["retry"]["max_infrastructure_attempts"] = 1
    payload["agent"] = {
        "connector": "livekit",
        "config": {},
        "secret_refs": {
            "LIVEKIT_URL": _store_vault_secret(organization, "lk-url-2", cust_url),
            "LIVEKIT_API_KEY": _store_vault_secret(organization, "lk-key-2", cust_key),
            "LIVEKIT_API_SECRET": _store_vault_secret(
                organization, "lk-secret-2", cust_secret
            ),
        },
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="redaction-livekit-crash"
    )
    gateway, provider = _prepare_launch_gateway(
        monkeypatch,
        settings,
        {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key-0002",
            "LIVEKIT_API_KEY": plat_key,
            "LIVEKIT_API_SECRET": plat_secret,
        },
    )

    attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    try:
        cached = cached_attempt_redaction_values(attempt.id)
        assert cached is not None
        assert {cust_key, cust_secret, plat_key, plat_secret} <= set(cached)

        uploaded = _install_memory_storage(monkeypatch)
        provider.sandbox.process.command_exit_code = 1
        provider.sandbox.process.command_status = "finished"
        provider.sandbox.process.entrypoint_output = (
            f"startup failed {cust_key} {plat_secret}"
        )
        provider.sandbox.process.process_output = (
            f"connecting wss://x.livekit.cloud {cust_key} {cust_secret} "
            f"{plat_key} {plat_secret}"
        )

        gateway.reconcile_completed(attempt)

        job.refresh_from_db()
        status_payload = serialize_job(job, audience="staff")
        failure = status_payload["status"]["failure"]
        assert failure["code"] == "guest_crashed"
        snapshot = json.loads(gzip.decompress(uploaded[-1]))
        for value in (cust_key, cust_secret, plat_key, plat_secret):
            assert value not in failure["details"]["process_logs"]
            assert value not in failure["details"]["guest_log_tail"]
            assert value not in snapshot["process_logs"]
            assert value not in snapshot["entrypoint_log"]
        assert "[REDACTED]" in failure["details"]["process_logs"]
    finally:
        forget_attempt_redaction_values(attempt.id)


@pytest.mark.django_db
def test_cache_miss_diagnostics_rebuild_preserves_colliding_secret_names(
    organization, settings, monkeypatch
):
    cust_sim_key = "cust-sim-key-0003"
    plat_sim_key = "plat-sim-key-0003"
    cust_browser_key = "cust-browser-key-0003"
    plat_browser_key = "plat-browser-key-0003"
    cust_lk_key = "cust-lk-key-0003"
    plat_lk_key = "plat-lk-key-0003"

    settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV = {
        "browserbase": "ALK_TEST_BROWSERBASE_KEY"
    }
    monkeypatch.setenv("ALK_TEST_BROWSERBASE_KEY", plat_browser_key)
    settings.LIVEKIT_URL = "wss://plat3.livekit.cloud"
    settings.LIVEKIT_API_KEY = plat_lk_key
    settings.LIVEKIT_API_SECRET = "plat-lk-secret-0003"

    payload = _payload()
    payload["agent"] = {
        "connector": "vapi",
        "config": {},
        "secret_refs": {
            "SIMULATOR_LIVEKIT_API_KEY": _store_vault_secret(
                organization, "cust-sim-3", cust_sim_key
            ),
            "browserbase": _store_vault_secret(
                organization, "cust-browser-3", cust_browser_key
            ),
            "LIVEKIT_API_KEY": _store_vault_secret(
                organization, "cust-lk-3", cust_lk_key
            ),
        },
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="redaction-cache-miss-collision"
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-cache-miss",
        snapshot_name="alk-hosted-v1",
    ).attempt
    forget_attempt_redaction_values(attempt.id)

    monkeypatch.setattr(
        f"{_GATEWAY}.resolve_platform_simulator_secrets",
        lambda: {"SIMULATOR_LIVEKIT_API_KEY": plat_sim_key},
    )
    uploaded = _install_memory_storage(monkeypatch)
    sandbox = _Sandbox()
    all_six = (
        cust_sim_key,
        plat_sim_key,
        cust_browser_key,
        plat_browser_key,
        cust_lk_key,
        plat_lk_key,
    )
    sandbox.process.entrypoint_output = "entry " + " ".join(all_six)
    sandbox.process.process_output = "worker " + " ".join(all_six)

    capture = HostedHarnessGateway._capture_diagnostics(attempt, sandbox, final=True)

    assert capture is not None
    snapshot = json.loads(gzip.decompress(uploaded[-1]))
    for value in all_six:
        assert value not in capture.entrypoint_log
        assert value not in capture.process_logs
        assert value not in snapshot["entrypoint_log"]
        assert value not in snapshot["process_logs"]
    assert "[REDACTED]" in capture.process_logs


@pytest.mark.django_db
def test_launch_preserves_customer_secret_sharing_policy_secret_alias(
    organization, settings, monkeypatch
):
    customer_collision_val = "cust-policy-alias-val-0004"
    trainer_policy_val = "trainer-policy-secret-0004"

    HostedHarnessSecret.no_workspace_objects.create(
        organization=organization,
        name="trainer-policy-ref-0004",
        version="1",
        encrypted_value=trainer_policy_val,
    )
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["agent"] = {
        "connector": "vapi",
        "config": {},
        "secret_refs": {
            POLICY_SECRET_ALIAS: _store_vault_secret(
                organization, "cust-policy-collision-4", customer_collision_val
            ),
        },
    }
    payload["metadata"] = {
        "policy_endpoint": {
            "base_url": "https://policy.example.com/v1",
            "secret": "trainer-policy-ref-0004",
            "url_mode": "header",
        }
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="redaction-policy-collision"
    )
    gateway, _ = _prepare_launch_gateway(
        monkeypatch,
        settings,
        {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key-0004",
        },
    )

    attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    try:
        cached = cached_attempt_redaction_values(attempt.id)
        assert cached is not None
        assert customer_collision_val in cached
        assert trainer_policy_val in cached
    finally:
        forget_attempt_redaction_values(attempt.id)


def test_redaction_values_accepts_multiple_mappings_and_decodes_each_credential_file():
    first_token = "first-decoded-secret-token-0005"
    second_token = "second-decoded-secret-token-0005"
    first_map = {
        "LIVEKIT_API_KEY": "cust-key-0005",
        "SHARED_FILE": encode_credential_file(
            "SHARED_FILE", f"{first_token}\n".encode()
        ),
    }
    second_map = {
        "LIVEKIT_API_KEY": "plat-key-0005",
        "SHARED_FILE": encode_credential_file(
            "SHARED_FILE", f"{second_token}\n".encode()
        ),
    }

    combined = redaction_values(first_map, second_map, extra=("extra-token-0005",))

    assert {
        "cust-key-0005",
        "plat-key-0005",
        first_token,
        second_token,
        "extra-token-0005",
    } <= set(combined)
    assert redaction_values({"ONLY_KEY": "single-map-val"}) == ("single-map-val",)
