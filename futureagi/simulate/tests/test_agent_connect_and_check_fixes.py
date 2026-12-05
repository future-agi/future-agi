"""Regression tests for agent connect, check failures, run-plan blocking, and UX messages."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessEnvironmentVersion,
    HarnessSuiteValidation,
    HarnessSuiteVersion,
    HostedHarnessJob,
)
from simulate.selectors.held_back import CAUSE_WORDS, person_failure_message
from simulate.serializers.requests.agent_definition import (
    AgentDefinitionCreateRequestSerializer,
    AgentDefinitionEditRequestSerializer,
)
from simulate.services.agent_version_steps import preflight_failure_message
from simulate.services.harness_agent_versions import (
    _report,
    apply_agent_version,
    reused_agent_runtime,
    version_not_ready_message,
)
from simulate.services.harness_versioning.candidate_sets import (
    _kept_as_written_scenarios,
)
from simulate.services.hosted_harness_gateway import (
    FAILURE_CAUSES,
    RUNTIME_VALIDATION_FAILED,
)

Status = HarnessAgentVersionRuntime.PreflightStatus


def _voice_payload(**overrides):
    base = {
        "agent_type": "voice",
        "agent_name": "Support agent",
        "provider": "others",
        "languages": ["en"],
        "commit_message": "Connected",
        "inbound": True,
        "contact_number": "+14155550199",
        "system_prompt": "Greet callers.",
    }
    base.update(overrides)
    return base


class TestSerializerValidationFixes:
    @pytest.mark.parametrize(
        "bad_url",
        [
            "https://not-wss.example.invalid",
            "http://lk.example.com",
            "not-a-url",
            "wss://user:pass@lk.example.com",
            "wss://",
        ],
    )
    def test_create_serializer_rejects_non_wss_livekit_url(self, bad_url):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload(
                provider="livekit_bridge",
                contact_number="",
                livekit_url=bad_url,
                livekit_agent_name="my-agent",
            )
        )
        assert not serializer.is_valid()
        assert "livekit_url" in serializer.errors
        assert "wss://" in str(serializer.errors["livekit_url"][0])

    def test_edit_serializer_rejects_non_wss_livekit_url(self):
        serializer = AgentDefinitionEditRequestSerializer(
            data={"livekit_url": "https://not-wss.example.invalid"}
        )
        assert not serializer.is_valid()
        assert "livekit_url" in serializer.errors

    def test_create_serializer_accepts_wss_livekit_url(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload(
                provider="livekit_bridge",
                contact_number="",
                livekit_url="wss://project.livekit.cloud",
                livekit_agent_name="my-agent",
            )
        )
        assert serializer.is_valid(), serializer.errors

    def test_phone_validation_unified_e164_range_and_message(self):
        ok_long = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload(contact_number="+44791112345678")
        )
        assert ok_long.is_valid(), ok_long.errors

        bad_chars = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload(contact_number="+1415abc0199")
        )
        assert not bad_chars.is_valid()
        msg = str(bad_chars.errors["contact_number"][0])
        assert "E.164" in msg
        assert "+14155550199" in msg

        too_short = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload(contact_number="+123456")
        )
        assert not too_short.is_valid()
        assert "E.164" in str(too_short.errors["contact_number"][0])


class TestCheckFailureAndSecretSafety:
    def test_report_keeps_only_safe_reason_codes_and_never_leaks_secrets(self):
        secret = "sk-super-secret-value-999"
        checks = [
            {
                "id": "provider_target",
                "label": "Provider agent reachable",
                "status": "failed",
                "detail": f"failed with {secret}",
                "missing": ["RETELL_API_KEY"],
                "reason_code": "not_found",
            },
            {
                "id": "credentials_valid",
                "label": "Credentials accepted by provider",
                "status": "failed",
                "detail": f"rejected {secret}",
                "missing": ["VAPI_API_KEY"],
                "reason_code": f"injected-{secret}",
            },
        ]
        probe = [
            {
                "provider": "vapi",
                "aliases": ["VAPI_API_KEY"],
                "ok": False,
                "message": f"rejected {secret}",
            }
        ]
        report = _report(checks, [], probe, None)
        serialized = json.dumps(report)

        assert secret not in serialized
        assert report["checks"][0]["reason_code"] == "not_found"
        assert "reason_code" not in report["checks"][1]

    def test_preflight_failure_message_distinguishes_target_from_credentials(self):
        report = {
            "checks": [
                {
                    "id": "credentials_valid",
                    "label": "Credentials accepted by provider",
                    "status": "passed",
                    "missing": [],
                },
                {
                    "id": "provider_target",
                    "label": "Provider agent reachable",
                    "status": "failed",
                    "missing": [],
                    "reason_code": "not_found",
                },
            ],
            "missing": [],
            "invalid": [],
            "unverified": [],
            "error": None,
        }
        msg = preflight_failure_message(report)
        assert "credentials didn't pass" not in msg.lower()
        assert "couldn't find this agent" in msg.lower()

    def test_version_not_ready_message_distinguishes_pending_failed_and_discarded(self):
        pending = HarnessAgentVersionRuntime(preflight_status=Status.PENDING)
        discarded = HarnessAgentVersionRuntime(preflight_status=Status.DISCARDED)
        failed = HarnessAgentVersionRuntime(
            preflight_status=Status.FAILED,
            preflight_report={
                "checks": [
                    {
                        "id": "provider_target",
                        "label": "Provider agent reachable",
                        "status": "failed",
                        "reason_code": "worker_not_joined",
                    }
                ]
            },
        )
        assert "still being checked" in version_not_ready_message(pending).lower()
        assert "discarded" in version_not_ready_message(discarded).lower()
        failed_msg = version_not_ready_message(failed).lower()
        assert "failed its check" in failed_msg
        assert "livekit" in failed_msg


class TestChatTargetFailedCauseAndWording:
    def test_chat_target_failed_is_a_first_class_failure_cause(self):
        assert "chat_target_failed" in FAILURE_CAUSES
        assert "chat_target_failed" in CAUSE_WORDS
        failure = {
            "code": "authoring_runtime_validation_failed",
            "cause": "chat_target_failed",
            "message": f"{RUNTIME_VALIDATION_FAILED}: submitted command produced no response",
        }
        msg = person_failure_message(failure)
        assert "returned no reply" in msg.lower()
        assert "recorded no cause" not in msg.lower()
        assert "submitted command produced no response" in msg


class TestLegacyRetellChatNormalization:
    def test_apply_agent_version_preserves_retell_chat_connector_on_legacy_runtime(
        self,
    ):
        runtime = HarnessAgentVersionRuntime(
            agent_definition_id=None,
            source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            source={"provider": "retell_chat", "assistant_id": "agent_123"},
            agent_payload={
                "connector": "retell",
                "mode": "connect_only",
                "config": {"agent_id": "agent_123"},
            },
        )
        payload = {
            "agent": {"connector": "retell_chat", "config": {}},
            "source": {"kind": "provider"},
        }
        apply_agent_version(payload, runtime)
        assert payload["agent"]["connector"] == "retell_chat"


def _make_harness_job(organization, workspace):
    return HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4().hex}",
        request_digest="sha256:" + "0" * 64,
        schema_version="1",
        payload={},
        state=HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
    )


@pytest.mark.integration
class TestFailedVersionReuseAndReconnectValidation:
    def test_reused_agent_runtime_skips_failed_connected_agent(
        self, db, settings, organization, workspace
    ):
        from simulate.services.harness_agent_versions import create_agent_version

        settings.HARNESS_VERSIONING_ENABLED = True
        definition = AgentDefinition.objects.create(
            agent_name="Offline LiveKit",
            agent_type="voice",
            provider="livekit_bridge",
            websocket_url="wss://lk.example.test",
            assistant_id="my-agent",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = create_agent_version(
            definition,
            parent=None,
            env=None,
            source={
                "provider": "livekit",
                "livekit_url": "wss://lk.example.test",
                "agent_name": "my-agent",
            },
            agent_payload={
                "connector": "livekit",
                "config": {
                    "livekit_url": "wss://lk.example.test",
                    "agent_name": "my-agent",
                },
            },
            trigger="connect",
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=version
        ).update(preflight_status=Status.FAILED)

        payload = {
            "source": {"kind": "provider"},
            "agent": {
                "connector": "livekit",
                "config": {
                    "livekit_url": "wss://lk.example.test",
                    "agent_name": "my-agent",
                },
            },
            "metadata": {},
        }
        assert reused_agent_runtime(organization.id, workspace.id, payload) is None

    def test_kept_as_written_scenarios_surfaced_from_suite_validation(
        self, db, organization, workspace
    ):
        job = _make_harness_job(organization, workspace)
        env_v = HarnessEnvironmentVersion.objects.create(
            job=job,
            organization=organization,
            workspace=workspace,
            version_number=1,
            archive_size=0,
            documents={},
        )
        suite_v = HarnessSuiteVersion.objects.create(
            job=job,
            organization=organization,
            workspace=workspace,
            version_number=1,
            archive_size=0,
            documents={},
        )
        HarnessSuiteValidation.objects.create(
            environment_version=env_v,
            suite_version=suite_v,
            status=HarnessSuiteValidation.Status.PARTIAL,
            proved_at=timezone.now(),
            proofs={
                "cancel_late": {
                    "format": 2,
                    "proved": False,
                    "holds": True,
                    "kept_as_written": True,
                    "blocked_reason": "policy_conflict",
                    "why": (
                        "a model judged that its expected outcome may contradict a cited rule:\n"
                        '  - possible conflict with rule:0 "Charge fee": waived fee'
                    ),
                },
                "book_room": {
                    "format": 2,
                    "proved": True,
                    "holds": True,
                },
            },
        )
        found = _kept_as_written_scenarios(
            {
                "environment_version_id": str(env_v.id),
                "suite_version_id": str(suite_v.id),
                "agent_version_id": str(uuid.uuid4()),
                "assembly_key": "k",
                "base_defaults": {"agent": "", "environment": "", "suite": ""},
                "drafts": {},
                "review_digest": "",
                "job_id": None,
                "at": "",
            }
        )
        assert len(found) == 1
        assert found[0]["key"] == "cancel_late"
        assert found[0]["warning"] == "policy_conflict"
        assert "contradict a cited rule" in found[0]["warning_text"].lower()

    def test_reconnecting_existing_agent_with_rejected_key_returns_422(
        self, auth_client, db
    ):
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.views import agent_definition as agent_definition_views

        payload = {
            "agent_type": "voice",
            "agent_name": "Harbor Vapi",
            "provider": "vapi",
            "assistant_id": "asst-reconnect-check",
            "api_key": "sk-valid-key-1234",
            "languages": ["en"],
            "commit_message": "Connected",
            "inbound": True,
        }
        with patch.object(
            agent_definition_views, "connect_document", return_value=None
        ):
            first = auth_client.post(
                "/simulate/agent-definitions/create/", payload, format="json"
            )
        assert first.status_code == 201, first.content

        with patch.object(
            agent_definition_views,
            "connect_document",
            side_effect=HostedHarnessError(
                "provider_key_rejected",
                "Vapi rejected that API key",
                status_code=422,
            ),
        ):
            second = auth_client.post(
                "/simulate/agent-definitions/create/",
                {**payload, "api_key": "sk-bad-key-9999"},
                format="json",
            )
        assert second.status_code == 422, second.content
        assert second.json()["code"] == "provider_key_rejected"

    def test_preview_run_reports_all_cases_blocked_when_readiness_blocks_every_case(
        self, db, settings, organization, workspace
    ):
        from simulate.services.harness_versioning.run_warnings import preview_run

        settings.HARNESS_VERSIONING_ENABLED = True
        job = _make_harness_job(organization, workspace)
        definition = AgentDefinition.objects.create(
            agent_name="LiveKit Offline",
            agent_type="voice",
            provider="livekit_bridge",
            websocket_url="wss://lk.example.test",
            assistant_id="my-agent",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        agent_v = AgentVersion.objects.create(
            agent_definition=definition,
            version_number=1,
            commit_message="v1",
            status=AgentVersion.StatusChoices.ACTIVE,
            organization=organization,
            workspace=workspace,
        )
        runtime = HarnessAgentVersionRuntime.objects.create(
            agent_definition=definition,
            agent_version=agent_v,
            organization=organization,
            workspace=workspace,
            source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            preflight_status=Status.FAILED,
            agent_payload={"connector": "livekit", "config": {}},
        )
        env_v = HarnessEnvironmentVersion.objects.create(
            job=job,
            organization=organization,
            workspace=workspace,
            version_number=1,
            archive_size=0,
            documents={},
        )
        suite_v = HarnessSuiteVersion.objects.create(
            job=job,
            organization=organization,
            workspace=workspace,
            version_number=1,
            archive_size=0,
            documents={"scenarios/s1.json": {"key": "s1", "name": "S1"}},
        )
        fake_pins = SimpleNamespace(
            agent_version=agent_v,
            environment_version=env_v,
            suite_version=suite_v,
            runtime=runtime,
            cached=True,
        )
        fake_plan = SimpleNamespace(
            held=frozenset({"s1"}),
            view={"next": None, "reasons": {"start": "Agent start-up check failed"}},
        )
        with (
            patch(
                "simulate.services.harness_versioning.run_warnings.resolve_run_pins",
                return_value=fake_pins,
            ),
            patch(
                "simulate.services.harness_versioning.run_warnings.run_warnings",
                return_value=[],
            ),
            patch(
                "simulate.services.harness_tool_reach.run_verdict",
                return_value={
                    "blocked_tools": [],
                    "runnable": True,
                    "blocked_code": None,
                    "held_back": 0,
                },
            ),
            patch(
                "simulate.services.harness_readiness.select_for_run",
                return_value=fake_plan,
            ),
        ):
            result = preview_run(job, scenario_keys=["s1"])

        assert result["runnable"] is False
        assert result["blocked_code"] == "all_cases_blocked"
        assert result["held_back"] == 1
