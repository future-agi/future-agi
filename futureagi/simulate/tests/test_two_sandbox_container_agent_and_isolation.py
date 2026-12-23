"""Tests for Wave 4B (Platform two-sandbox Docker agent) & W0-1 fail-closed isolation gate."""

from __future__ import annotations

import json
import sys
import types
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from simulate.models import HostedHarnessAttempt
from simulate.services import (
    harness_image_world_sandbox,
    harness_image_worlds,
    helper_sandbox,
    hosted_harness_gateway,
)
from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.harness_image_world_sandbox import (
    INSPECT_TIMEOUT_WRAPPER_SECONDS,
    REQUEST_PATH,
    RESPONSE_PATH,
    RESPONSE_VERSION,
    inspect_in_sandbox,
)
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.services.hosted_harness_gateway import (
    ContainerAgentConnection,
    HostedHarnessGateway,
    _requires_strict_process_isolation,
    _validate_egress_host,
    _with_allowed_domain,
    provision_container_agent_sandbox,
)
from simulate.services.hosted_sandbox import (
    SandboxCommandRequest,
    SandboxCommandStep,
    SandboxIsolationUnavailable,
    SandboxLaunchSpec,
    SandboxProviderError,
)
from simulate.services.hosted_sandbox.daytona import DaytonaProcessProxy
from simulate.services.hosted_sandbox.e2b import (
    E2BProcess,
    E2BSandbox,
    E2BSandboxRuntimeProvider,
    clear_oci_image_template_cache,
    import_oci_image_template,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.sandbox_reads import reading_exec

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
PINNED_AGENT_IMAGE = f"ghcr.io/acme/invoice-ocr-agent@{DIGEST_B}"

SAMPLE_AGENT_CONTRACT: dict[str, Any] = {
    "protocol": "http_multipart",
    "method": "POST",
    "path": "/extract",
    "port": 8080,
    "field_name": "document",
    "content_type": "multipart/form-data",
    "detected_input_modality": "ocr_document",
    "command": [],
    "confidence": 0.94,
    "evidence": ["OpenAPI POST /extract accepts multipart/form-data field 'document'"],
}


# ---------------------------------------------------------------------------
# 1. W0-1 Fail-Closed Process Isolation Gate
# ---------------------------------------------------------------------------


class TestStrictProcessIsolationGate:
    def test_false_for_standard_hosted_agent_when_flag_disabled(self, settings):
        settings.RL_SESSION_REQUIRE_ISOLATION = False
        steps = (SandboxCommandStep("python -m fi.alk.harness.hosted_entrypoint", harness=True),)
        job = SimpleNamespace(
            payload={
                "source": {"kind": "remote", "endpoint": "https://agent.example.com"},
                "agent": {"connector": "hosted_agent"},
                "metadata": {
                    "materialized_suite": True,
                    "has_private_ground_truth": True,
                    "input_modality": "ocr_document",
                },
            }
        )
        assert _requires_strict_process_isolation(job, steps) is False

    def test_false_for_remote_agent_when_flag_disabled(self, settings):
        settings.RL_SESSION_REQUIRE_ISOLATION = False
        steps = (SandboxCommandStep("python -m fi.alk.harness.hosted_entrypoint", harness=True),)
        job = SimpleNamespace(
            payload={
                "source": {"kind": "remote", "endpoint": "https://agent.example.com"},
                "agent": {"connector": "http"},
                "metadata": {"materialized_suite": True},
            }
        )
        assert _requires_strict_process_isolation(job, steps) is False

    def test_false_when_no_harness_steps_even_if_flag_enabled(self, settings):
        settings.RL_SESSION_REQUIRE_ISOLATION = True
        steps = (SandboxCommandStep("python -m fi.alk.harness.releases compose", harness=False),)
        job = SimpleNamespace(
            payload={
                "source": {"kind": "archive"},
                "metadata": {"materialized_suite": True, "code_agent": {"entry": "app.py"}},
            }
        )
        assert _requires_strict_process_isolation(job, steps) is False

    def test_true_when_setting_enabled_for_any_harness_step(self, settings):
        settings.RL_SESSION_REQUIRE_ISOLATION = True
        steps = (SandboxCommandStep("python -m fi.alk.harness.hosted_entrypoint", harness=True),)
        job = SimpleNamespace(
            payload={
                "source": {"kind": "remote"},
                "agent": {"connector": "hosted_agent"},
                "metadata": {},
            }
        )
        assert _requires_strict_process_isolation(job, steps) is True

    @pytest.mark.parametrize(
        "source,metadata",
        [
            (
                {"kind": "remote"},
                {"code_agent": {"entry": "agent.py"}, "materialized_suite": True},
            ),
            (
                {"kind": "archive"},
                {"has_private_ground_truth": True},
            ),
            (
                {"kind": "github"},
                {"input_modality": "ocr_document"},
            ),
            (
                {"kind": "archive"},
                {"input_modality": "speech_asr"},
            ),
            (
                {"kind": "github"},
                {"input_modality": "multimodal_vqa"},
            ),
            (
                {"kind": "archive"},
                {"input_modality": "procedural_sim"},
            ),
            (
                {"kind": "archive"},
                {"design": {"modality": "ocr_document"}},
            ),
            (
                {"kind": "remote"},
                {
                    "code_agent": {"entry": "agent.py"},
                    "release": {"synthetic_modality": True},
                },
            ),
            (
                {"kind": "remote"},
                {
                    "code_agent": {"entry": "agent.py"},
                    "release_composition": {
                        "suites": [{"name": "ap_ocr", "materialized_suite": True}]
                    },
                },
            ),
        ],
    )
    def test_true_for_untrusted_code_agent_against_private_gt_or_synthetic_bundle(
        self, settings, source, metadata
    ):
        settings.RL_SESSION_REQUIRE_ISOLATION = False
        steps = (
            SandboxCommandStep("python -m fi.alk.harness.releases compose", harness=False),
            SandboxCommandStep("python -m fi.alk.harness.hosted_entrypoint", harness=True),
        )
        job = SimpleNamespace(
            payload={
                "source": source,
                "agent": {"connector": "http"},
                "metadata": metadata,
            }
        )
        assert _requires_strict_process_isolation(job, steps) is True

    def test_false_for_plain_text_code_agent_without_private_gt_when_flag_disabled(
        self, settings
    ):
        settings.RL_SESSION_REQUIRE_ISOLATION = False
        steps = (SandboxCommandStep("python -m fi.alk.harness.hosted_entrypoint", harness=True),)
        job = SimpleNamespace(
            payload={
                "source": {"kind": "github"},
                "agent": {"connector": "http"},
                "metadata": {"design": {"modality": "chat"}},
            }
        )
        assert _requires_strict_process_isolation(job, steps) is False

    def test_daytona_and_e2b_without_marker_fail_closed_when_isolation_required(self):
        step = SandboxCommandStep("python -m fi.alk.harness.hosted_entrypoint", harness=True)
        request = SandboxCommandRequest(
            command=step.command,
            run_async=True,
            steps=(step,),
            require_isolation=True,
        )

        # Daytona cannot isolate -> raises SandboxIsolationUnavailable.
        daytona_proc = DaytonaProcessProxy(SimpleNamespace())
        with pytest.raises(SandboxIsolationUnavailable):
            daytona_proc.execute_session_command("entrypoint", request)

        # E2B missing /opt/alk/process-isolation -> raises SandboxIsolationUnavailable.
        fake_raw = SimpleNamespace(
            sandbox_id="sbx-no-iso",
            commands=SimpleNamespace(
                run=lambda cmd, **_kw: SimpleNamespace(stdout="", stderr="", exit_code=1)
            ),
        )
        e2b_proc = E2BProcess(fake_raw, "svc-control")
        with pytest.raises(SandboxIsolationUnavailable):
            e2b_proc.execute_session_command("entrypoint", request)


# ---------------------------------------------------------------------------
# 2. E2B OCI Template Import & Non-ALK Sandbox Boot
# ---------------------------------------------------------------------------


def _install_fake_e2b_sdk(monkeypatch, *, sandbox_factory, template_cls=None):
    fake_mod = types.ModuleType("e2b")
    fake_mod.Sandbox = SimpleNamespace(create=sandbox_factory)
    if template_cls is not None:
        fake_mod.Template = template_cls
    monkeypatch.setitem(sys.modules, "e2b", fake_mod)
    return fake_mod


class _FakeRawE2BSandbox:
    def __init__(
        self,
        *,
        sandbox_id: str = "sbx-agent-001",
        traffic_access_token: str = "tok-e2b-secret-xyz",
        host_suffix: str = "e2b.app",
    ) -> None:
        self.sandbox_id = sandbox_id
        self.traffic_access_token = traffic_access_token
        self._host_suffix = host_suffix
        self.command_runs: list[tuple[str, dict[str, Any]]] = []
        self.killed = False
        self.commands = SimpleNamespace(run=self._run)

    def _run(self, command: str, **kwargs: Any) -> Any:
        self.command_runs.append((command, kwargs))
        return SimpleNamespace(exit_code=0, stdout="", stderr="")

    def get_host(self, port: int) -> str:
        return f"{port}-{self.sandbox_id}.{self._host_suffix}"

    def kill(self) -> bool:
        self.killed = True
        return True


def _configure_e2b_settings(settings) -> None:
    settings.E2B_API_KEY = "e2b-test-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 3600


class TestE2BCustomerOCIImageAndSkipBootstrap:
    def setup_method(self):
        clear_oci_image_template_cache()

    def teardown_method(self):
        clear_oci_image_template_cache()

    def test_import_oci_image_template_builds_and_caches_by_digest(
        self, settings, monkeypatch
    ):
        _configure_e2b_settings(settings)
        from_image_calls: list[tuple[str, dict[str, Any]]] = []
        set_envs_calls: list[dict[str, str]] = []
        build_calls: list[dict[str, Any]] = []

        class FakeTemplate:
            def from_image(self, image_ref: str, **kwargs: Any) -> FakeTemplate:
                from_image_calls.append((image_ref, dict(kwargs)))
                return self

            def set_envs(self, envs: dict[str, str]) -> FakeTemplate:
                set_envs_calls.append(dict(envs))
                return self

            @staticmethod
            def build(template: Any, **kwargs: Any) -> Any:
                build_calls.append({"template": template, **kwargs})
                return SimpleNamespace(name=kwargs["name"], build_id="bld-9988")

        _install_fake_e2b_sdk(
            monkeypatch,
            sandbox_factory=lambda **_kw: _FakeRawE2BSandbox(),
            template_cls=FakeTemplate,
        )

        ref1 = import_oci_image_template(
            PINNED_AGENT_IMAGE,
            username="robot",
            password="ghp_secret_password",
            cpu_count=2,
            memory_mb=2048,
            envs={"LOG_LEVEL": "info"},
        )
        # Second call with same pinned digest hits cache (no second build).
        ref2 = import_oci_image_template(
            PINNED_AGENT_IMAGE,
            username="robot",
            password="ghp_secret_password",
            cpu_count=2,
            memory_mb=2048,
            envs={"LOG_LEVEL": "info"},
        )

        expected_name = f"alk-agent-{DIGEST_B.split(':', 1)[1][:16]}"
        assert ref1 == f"{expected_name}:bld-9988"
        assert ref2 == ref1
        assert len(build_calls) == 1
        assert from_image_calls == [
            (
                PINNED_AGENT_IMAGE,
                {"username": "robot", "password": "ghp_secret_password"},
            )
        ]
        assert set_envs_calls == [{"LOG_LEVEL": "info"}]
        assert build_calls[0]["cpu_count"] == 2
        assert build_calls[0]["memory_mb"] == 2048
        assert build_calls[0]["api_key"] == "e2b-test-key"

    def test_create_with_skip_alk_bootstrap_skips_venv_bootstrap_and_exposes_host_and_token(
        self, settings, monkeypatch
    ):
        _configure_e2b_settings(settings)
        create_calls: list[dict[str, Any]] = []
        raw_sbx = _FakeRawE2BSandbox(
            sandbox_id="sbx-b900",
            traffic_access_token="tok-sbx-b900",
        )

        def fake_create(**kwargs: Any) -> _FakeRawE2BSandbox:
            create_calls.append(dict(kwargs))
            return raw_sbx

        _install_fake_e2b_sdk(monkeypatch, sandbox_factory=fake_create)
        provider = E2BSandboxRuntimeProvider()

        spec = SandboxLaunchSpec(
            cpu_units=2,
            memory_mb=2048,
            disk_gb=4,
            ttl_seconds=600,
            os_user="root",
            labels={"futureagi.role": "container-agent"},
            allowed_domains=("proxy.futureagi.com",),
            unrestricted_egress=False,
            runtime_name="alk-agent-bbbb:bld-9988",
            bounded_lease=True,
        )
        sbx = provider.create(
            spec,
            timeout=120,
            skip_alk_bootstrap=True,
            custom_template="alk-agent-bbbb:bld-9988",
            envs={"AGENT_MODE": "eval"},
        )

        assert isinstance(sbx, E2BSandbox)
        # ALK /opt/alk-venv bootstrap command must NOT have executed!
        assert raw_sbx.command_runs == []
        assert sbx.get_host(8080) == "8080-sbx-b900.e2b.app"
        assert sbx.traffic_access_token == "tok-sbx-b900"
        assert len(create_calls) == 1
        assert create_calls[0]["template"] == "alk-agent-bbbb:bld-9988"
        assert create_calls[0]["secure"] is True
        assert create_calls[0]["network"] == {
            "allow_public_traffic": False,
            "deny_out": ["0.0.0.0/0"],
            "allow_out": ["proxy.futureagi.com"],
        }
        assert create_calls[0]["envs"] == {"AGENT_MODE": "eval"}

    def test_create_without_skip_alk_bootstrap_still_runs_alk_bootstrap(
        self, settings, monkeypatch
    ):
        _configure_e2b_settings(settings)
        raw_sbx = _FakeRawE2BSandbox(sandbox_id="sbx-alk-std")
        _install_fake_e2b_sdk(monkeypatch, sandbox_factory=lambda **_kw: raw_sbx)
        provider = E2BSandboxRuntimeProvider()

        spec = SandboxLaunchSpec(
            cpu_units=2,
            memory_mb=2048,
            disk_gb=4,
            ttl_seconds=600,
            os_user="svc-control",
            labels={"futureagi.job": "std"},
            allowed_domains=("api.futureagi.com",),
            unrestricted_egress=False,
            runtime_name="alk-hosted:build-123",
            bounded_lease=True,
        )
        provider.create(spec, timeout=120)
        assert len(raw_sbx.command_runs) == 1
        assert "/opt/alk-venv/bin/python" in raw_sbx.command_runs[0][0]

    def test_create_customer_agent_sandbox_returns_handle_host_and_token_and_cleans_on_missing_token(
        self, settings, monkeypatch
    ):
        _configure_e2b_settings(settings)
        create_calls: list[dict[str, Any]] = []
        raw_ok = _FakeRawE2BSandbox(
            sandbox_id="sbx-cust-1",
            traffic_access_token="tok-cust-1",
        )
        raw_bad = _FakeRawE2BSandbox(
            sandbox_id="sbx-cust-bad",
            traffic_access_token="",
        )
        queue = [raw_ok, raw_bad]

        def fake_create(**kwargs: Any) -> _FakeRawE2BSandbox:
            create_calls.append(dict(kwargs))
            return queue.pop(0)

        _install_fake_e2b_sdk(monkeypatch, sandbox_factory=fake_create)
        provider = E2BSandboxRuntimeProvider()

        sbx, host, token = provider.create_customer_agent_sandbox(
            "alk-agent-bbbb:bld-1",
            port=8080,
            lease_ttl=900,
            allowed_domains=("gateway.futureagi.com",),
            envs={"MODEL_PROXY": "https://gateway.futureagi.com"},
        )
        assert sbx.id == "sbx-cust-1"
        assert host == "8080-sbx-cust-1.e2b.app"
        assert token == "tok-cust-1"
        assert raw_ok.command_runs == []
        assert create_calls[0]["secure"] is True
        assert create_calls[0]["network"] == {
            "allow_public_traffic": False,
            "deny_out": ["0.0.0.0/0"],
            "allow_out": ["gateway.futureagi.com"],
        }

        # Missing traffic_access_token fails closed AND kills the sandbox immediately.
        with pytest.raises(SandboxProviderError):
            provider.create_customer_agent_sandbox(
                "alk-agent-bbbb:bld-1",
                port=8080,
                lease_ttl=900,
            )
        assert raw_bad.killed is True


# ---------------------------------------------------------------------------
# 3. Two-Sandbox Orchestration (`provision_container_agent_sandbox` & Gateway)
# ---------------------------------------------------------------------------


class _FakeTwoSandboxProvider:
    name = "e2b"
    api_key = "e2b-test-key"
    runtime_name = "alk-hosted:build-123"
    runtime_digest = "build-123"
    max_egress_domains = None
    create_timeout_seconds = 60

    def __init__(self, *, fail_controller_create: bool = False) -> None:
        self.events: list[str] = []
        self.fail_controller_create = fail_controller_create
        self.agent_sandboxes: list[Any] = []
        self.controller_specs: list[SandboxLaunchSpec] = []
        self.deleted_ids: list[str] = []
        self.controller_sandbox: Any = None

    def create_customer_agent_sandbox(
        self,
        template_ref: str,
        *,
        port: int,
        lease_ttl: int,
        allowed_domains: tuple[str, ...] = (),
        envs: dict[str, str] | None = None,
    ) -> tuple[Any, str, str]:
        self.events.append("create_sandbox_b")
        sbx_id = f"sbx-b-{len(self.agent_sandboxes) + 1}"
        sbx = SimpleNamespace(
            id=sbx_id,
            template_ref=template_ref,
            port=port,
            lease_ttl=lease_ttl,
            allowed_domains=allowed_domains,
            envs=envs,
            traffic_access_token=f"tok-{sbx_id}",
        )
        self.agent_sandboxes.append(sbx)
        return sbx, f"{port}-{sbx_id}.e2b.app", f"tok-{sbx_id}"

    def create(self, spec: SandboxLaunchSpec, *, timeout: int) -> Any:
        del timeout
        self.events.append("create_sandbox_a")
        self.controller_specs.append(spec)
        if self.fail_controller_create:
            raise SandboxProviderError("controller boot failed", status_code=503)
        session_request_box: dict[str, Any] = {}

        def _exec_session(_sid: str, req: SandboxCommandRequest) -> Any:
            session_request_box["request"] = req
            return SimpleNamespace(cmd_id="101:abcdef0123456789abcdef0123456789")

        sbx = SimpleNamespace(
            id="sbx-a-1",
            fs=SimpleNamespace(upload_file=lambda _b, _p: None),
            process=SimpleNamespace(
                exec=lambda _cmd, **_kw: SimpleNamespace(exit_code=0, result="", stdout="", stderr=""),
                create_session=lambda _sid: None,
                execute_session_command=_exec_session,
            ),
            session_request_box=session_request_box,
        )
        self.controller_sandbox = sbx
        return sbx

    def get(self, sandbox_id: str, **_kw: Any) -> Any:
        for sbx in self.agent_sandboxes:
            if sbx.id == sandbox_id:
                return sbx
        if self.controller_sandbox and self.controller_sandbox.id == sandbox_id:
            return self.controller_sandbox
        raise AssertionError(f"unexpected get({sandbox_id!r})")

    def renew_ttl(self, _sandbox: Any, _ttl_seconds: int) -> None:
        return None

    def delete(self, sandbox: Any, *, timeout: int = 60, wait: bool = True) -> bool:
        del timeout, wait
        self.events.append(f"delete:{sandbox.id}")
        self.deleted_ids.append(sandbox.id)
        return True


class TestTwoSandboxOrchestration:
    def test_provision_boots_sandbox_b_first_wires_sandbox_a_and_tears_down_on_controller_error(
        self, monkeypatch
    ):
        provider = _FakeTwoSandboxProvider()
        imported: list[dict[str, Any]] = []

        def fake_import(image_ref: str, **kwargs: Any) -> str:
            imported.append({"image_ref": image_ref, **kwargs})
            return "alk-agent-bbbb:bld-42"

        monkeypatch.setattr(
            hosted_harness_gateway, "import_oci_image_template", fake_import
        )

        # Simulate controller Sandbox A failing mid-flight after Sandbox B boots.
        with pytest.raises(RuntimeError, match="sandbox A exploded"):
            with provision_container_agent_sandbox(
                provider,
                image_digest_ref=PINNED_AGENT_IMAGE,
                agent_contract=SAMPLE_AGENT_CONTRACT,
                model_proxy_domains=("proxy.futureagi.com",),
                registry_creds={"username": "u", "token": "p"},
                lease_ttl=1200,
            ) as conn:
                assert isinstance(conn, ContainerAgentConnection)
                assert conn.host == "8080-sbx-b-1.e2b.app"
                assert conn.url == "https://8080-sbx-b-1.e2b.app"
                assert conn.traffic_access_token == "tok-sbx-b-1"
                assert conn.template_ref == "alk-agent-bbbb:bld-42"

                # Must pass Platform egress host validation!
                _validate_egress_host(conn.host)

                # Sandbox B's egress is strictly limited to model_proxy_domains.
                assert provider.agent_sandboxes[0].allowed_domains == (
                    "proxy.futureagi.com",
                )

                # Sandbox A adds Sandbox B's exact host to allowed_domains.
                base_a_spec = SandboxLaunchSpec(
                    cpu_units=4,
                    memory_mb=8192,
                    disk_gb=10,
                    ttl_seconds=1200,
                    os_user="svc-control",
                    labels={},
                    allowed_domains=("platform.futureagi.com",),
                )
                updated_a_spec = _with_allowed_domain(base_a_spec, conn.host)
                assert "8080-sbx-b-1.e2b.app" in updated_a_spec.allowed_domains

                # Controller-only harness env carries URL, token, and contract JSON.
                env = conn.harness_env()
                assert env["ALK_CONTAINER_AGENT_URL"] == "https://8080-sbx-b-1.e2b.app"
                assert env["ALK_CONTAINER_AGENT_TRAFFIC_TOKEN"] == "tok-sbx-b-1"
                assert json.loads(env["ALK_CONTAINER_AGENT_CONTRACT_JSON"]) == SAMPLE_AGENT_CONTRACT

                # Now simulate controller Sandbox A creation raising!
                provider.events.append("controller_a_boom")
                raise RuntimeError("sandbox A exploded")

        # Sandbox B MUST have been created first and torn down in finally:
        assert provider.events == [
            "create_sandbox_b",
            "controller_a_boom",
            "delete:sbx-b-1",
        ]
        assert provider.deleted_ids == ["sbx-b-1"]
        assert imported[0]["image_ref"] == PINNED_AGENT_IMAGE
        assert imported[0]["username"] == "u"
        assert imported[0]["password"] == "p"

    def test_provision_rejects_private_model_proxy_domain(self):
        provider = _FakeTwoSandboxProvider()
        with pytest.raises(HostedHarnessError) as exc_info:
            with provision_container_agent_sandbox(
                provider,
                image_digest_ref=PINNED_AGENT_IMAGE,
                agent_contract=SAMPLE_AGENT_CONTRACT,
                model_proxy_domains=("169.254.169.254",),
            ):
                pass
        assert exc_info.value.code == "egress_domain_private"
        assert provider.agent_sandboxes == []

    @pytest.mark.django_db
    def test_gateway_launch_wires_two_sandboxes_and_cleans_companion_on_failure_and_delete(
        self, organization, monkeypatch
    ):
        def _agent_container_payload() -> dict[str, Any]:
            payload = hosted_job_payload()
            payload["source"] = {
                "kind": "remote",
                "endpoint": "https://agent.example.com",
                "visibility": "public",
            }
            payload["metadata"] = {
                **(payload.get("metadata") or {}),
                "container_image_purpose": "agent",
                "agent_contract": SAMPLE_AGENT_CONTRACT,
                "input_modality": "ocr_document",
                "container_image": {
                    "image_ref": PINNED_AGENT_IMAGE,
                    "resolved_image_digest": PINNED_AGENT_IMAGE,
                },
            }
            return payload

        monkeypatch.setattr(
            "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
            lambda _cid, _base_url: None,
        )

        monkeypatch.setattr(
            hosted_harness_gateway,
            "import_oci_image_template",
            lambda _ref, **_kw: "alk-agent-bbbb:bld-77",
        )
        monkeypatch.setattr(
            hosted_harness_gateway,
            "_platform_simulator_material",
            lambda: {
                "ALK_HARNESS": "vertex-gemini",
                "ALK_HARNESS_MODEL": "gemini-3.7-flash",
                "AGENTCC_BASE_URL": "https://gateway.futureagi.com",
                "AGENTCC_API_KEY": "sim-key-123",
            },
        )
        monkeypatch.setattr(
            hosted_harness_gateway,
            "_require_ephemeral_sandbox_key",
            lambda sim_env, **_kw: (dict(sim_env), "ephem-key-1"),
        )
        monkeypatch.setattr(
            hosted_harness_gateway,
            "_require_scoped_model_sandbox_env",
            lambda sim_env, **_kw: (dict(sim_env), "ephem-key-1", None),
        )
        selected_capacity = SandboxCapacity(
            "selected", 4, 8192, 10, 1, "alk-hosted:build-123", "build-123"
        )

        # Case 1: Happy path -> Sandbox B boots BEFORE Sandbox A, host added to Sandbox A
        # allowed_domains, env vars injected into controller Sandbox A, and companion cleaned
        # up when _delete_and_record runs.
        job_ok, _ = create_hosted_job(
            organization,
            _agent_container_payload(),
            idempotency_key=f"two-sbx-ok-{uuid.uuid4().hex[:8]}",
        )
        provider_ok = _FakeTwoSandboxProvider(fail_controller_create=False)
        gw_ok = object.__new__(HostedHarnessGateway)
        gw_ok.client = provider_ok
        gw_ok.snapshot = provider_ok.runtime_name
        gw_ok.snapshot_digest = provider_ok.runtime_digest

        with patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ):
            attempt_ok = gw_ok.launch(
                job_ok, endpoint_base_url="https://platform.example.com"
            )

        assert attempt_ok.state == HostedHarnessAttempt.State.RUNNING
        assert provider_ok.events == ["create_sandbox_b", "create_sandbox_a"]
        assert "8080-sbx-b-1.e2b.app" in provider_ok.controller_specs[0].allowed_domains
        req_env = provider_ok.controller_sandbox.session_request_box["request"].env
        assert req_env["ALK_CONTAINER_AGENT_URL"] == "https://8080-sbx-b-1.e2b.app"
        assert req_env["ALK_CONTAINER_AGENT_TRAFFIC_TOKEN"] == "tok-sbx-b-1"
        assert json.loads(req_env["ALK_CONTAINER_AGENT_CONTRACT_JSON"]) == SAMPLE_AGENT_CONTRACT
        # Sandbox B stays alive while attempt is running.
        assert provider_ok.deleted_ids == []

        # Deleting the attempt tears down BOTH Sandbox A and companion Sandbox B.
        gw_ok._delete_and_record(attempt_ok)
        assert "sbx-a-1" in provider_ok.deleted_ids
        assert "sbx-b-1" in provider_ok.deleted_ids

        # Case 2: Controller Sandbox A create fails -> Sandbox B MUST be torn down immediately!
        job_fail, _ = create_hosted_job(
            organization,
            _agent_container_payload(),
            idempotency_key=f"two-sbx-fail-{uuid.uuid4().hex[:8]}",
        )
        provider_fail = _FakeTwoSandboxProvider(fail_controller_create=True)
        gw_fail = object.__new__(HostedHarnessGateway)
        gw_fail.client = provider_fail
        gw_fail.snapshot = provider_fail.runtime_name
        gw_fail.snapshot_digest = provider_fail.runtime_digest

        with patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=selected_capacity,
        ):
            attempt_fail = gw_fail.launch(
                job_fail, endpoint_base_url="https://platform.example.com"
            )

        assert attempt_fail.state == HostedHarnessAttempt.State.FAILED
        assert provider_fail.events == [
            "create_sandbox_b",
            "create_sandbox_a",
            "delete:sbx-b-1",
        ]
        assert provider_fail.deleted_ids == ["sbx-b-1"]


# ---------------------------------------------------------------------------
# 4. E2B Inspection Sandbox `purpose` Forwarding (`harness_image_world_sandbox.py`)
# ---------------------------------------------------------------------------


class _InspectFakeSandbox:
    def __init__(self, response_body: bytes) -> None:
        self.id = f"sbx-insp-{uuid.uuid4().hex[:8]}"
        self.uploads: dict[str, bytes] = {}
        self.exec_calls: list[tuple[str, dict[str, str] | None, int | None]] = []
        self.deleted = False
        self._files: dict[str, Any] = {RESPONSE_PATH: response_body}

        def _upload(data: bytes, path: str) -> None:
            self.uploads[path] = data

        def _run(
            command: str,
            env: dict[str, str] | None = None,
            timeout: int | None = None,
            **_kwargs: Any,
        ) -> Any:
            self.exec_calls.append((command, env, timeout))
            return SimpleNamespace(exit_code=0, stderr="", stdout="")

        self.fs = SimpleNamespace(upload_file=_upload)
        self.process = SimpleNamespace(exec=reading_exec(self._files, _run))

    def delete(self) -> None:
        self.deleted = True


class _InspectFakeProvider:
    runtime_name = "test-e2b-template"
    create_timeout_seconds = 10

    def __init__(self, sandboxes: list[_InspectFakeSandbox]) -> None:
        self._queue = list(sandboxes)

    def create(self, _spec: SandboxLaunchSpec, *, timeout: int) -> _InspectFakeSandbox:
        del timeout
        return self._queue.pop(0)


@pytest.mark.django_db
class TestInspectInSandboxPurposeForwarding:
    def _ok_agent_response(self) -> bytes:
        return json.dumps(
            {
                "version": RESPONSE_VERSION,
                "operation": "inspect",
                "ok": True,
                "result": {
                    "image_ref": PINNED_AGENT_IMAGE,
                    "runtime": "auto",
                    "probe_source": "oci_registry",
                    "resolved_image_digest": PINNED_AGENT_IMAGE,
                    "purpose": "agent",
                    "agent_contract_candidates": [SAMPLE_AGENT_CONTRACT],
                },
            }
        ).encode("utf-8")

    def test_inspect_in_sandbox_forwards_purpose_agent_and_keeps_world_unchanged(
        self, settings, monkeypatch
    ):
        settings.HARNESS_CONTAINER_IMAGE_EXECUTOR = "sandbox"
        settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = ()
        monkeypatch.setattr(
            harness_image_worlds, "_assert_registry_host_public", lambda _ref: None
        )
        monkeypatch.setattr(
            harness_image_world_sandbox, "_alk_source_overlay", lambda: None
        )
        monkeypatch.setattr(helper_sandbox.time, "sleep", lambda _s: None)

        agent_sbx = _InspectFakeSandbox(self._ok_agent_response())
        world_sbx = _InspectFakeSandbox(self._ok_agent_response())
        provider = _InspectFakeProvider([agent_sbx, world_sbx])
        monkeypatch.setattr(
            harness_image_world_sandbox, "get_sandbox_provider", lambda: provider
        )

        # 1. purpose="agent" forwards --purpose agent on CLI and purpose in JSON payload.
        agent_result = inspect_in_sandbox(
            PINNED_AGENT_IMAGE, "auto", purpose="agent"
        )
        assert agent_result["agent_contract_candidates"] == [SAMPLE_AGENT_CONTRACT]
        agent_cmd, _, _ = agent_sbx.exec_calls[0]
        assert agent_cmd == (
            f"timeout -k 5 {INSPECT_TIMEOUT_WRAPPER_SECONDS} "
            "python -m fi.alk.harness.container_image "
            f"--request {REQUEST_PATH} --output {RESPONSE_PATH} --purpose agent"
        )
        agent_req = json.loads(agent_sbx.uploads[REQUEST_PATH].decode("utf-8"))
        assert agent_req["purpose"] == "agent"
        assert agent_sbx.deleted is True

        # 2. purpose="world" (default) omits --purpose from CLI and omits purpose from JSON payload.
        inspect_in_sandbox(PINNED_AGENT_IMAGE, "auto", purpose="world")
        world_cmd, _, _ = world_sbx.exec_calls[0]
        assert world_cmd == (
            f"timeout -k 5 {INSPECT_TIMEOUT_WRAPPER_SECONDS} "
            "python -m fi.alk.harness.container_image "
            f"--request {REQUEST_PATH} --output {RESPONSE_PATH}"
        )
        world_req = json.loads(world_sbx.uploads[REQUEST_PATH].decode("utf-8"))
        assert "purpose" not in world_req
        assert world_sbx.deleted is True

    def test_alk_inspect_signature_introspection_auto_forwards_purpose_agent(
        self, settings, monkeypatch
    ):
        settings.HARNESS_CONTAINER_IMAGE_EXECUTOR = "sandbox"
        settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = ()
        monkeypatch.setattr(
            harness_image_worlds, "_assert_registry_host_public", lambda _ref: None
        )
        monkeypatch.setattr(
            harness_image_world_sandbox, "_alk_source_overlay", lambda: None
        )
        monkeypatch.setattr(helper_sandbox.time, "sleep", lambda _s: None)

        agent_sbx = _InspectFakeSandbox(self._ok_agent_response())
        provider = _InspectFakeProvider([agent_sbx])
        monkeypatch.setattr(
            harness_image_world_sandbox, "get_sandbox_provider", lambda: provider
        )

        result = harness_image_worlds._alk_inspect(
            PINNED_AGENT_IMAGE, "auto", purpose="agent"
        )
        assert result["agent_contract_candidates"] == [SAMPLE_AGENT_CONTRACT]
        cmd, _, _ = agent_sbx.exec_calls[0]
        assert cmd.endswith("--purpose agent")

    def test_inspect_in_sandbox_rejects_invalid_purpose(self):
        with pytest.raises(HostedHarnessError) as exc_info:
            inspect_in_sandbox(PINNED_AGENT_IMAGE, "auto", purpose="invalid")
        assert exc_info.value.code == "purpose_invalid"
        assert exc_info.value.status_code == 400
