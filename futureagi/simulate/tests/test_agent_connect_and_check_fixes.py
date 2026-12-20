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
from simulate.serializers.agent_definition import AgentDefinitionSerializer
from simulate.serializers.requests.agent_definition import (
    AgentDefinitionCreateRequestSerializer,
    AgentDefinitionEditRequestSerializer,
    validate_agent_edit_changes,
)
from simulate.services.agent_version_steps import (
    check_failure,
    preflight_failure_message,
)
from simulate.services.harness_agent_versions import (
    _report,
    apply_agent_version,
    reused_agent_runtime,
    version_not_ready_message,
)
from simulate.services.harness_versioning.candidate_sets import (
    _kept_as_written_scenarios,
)
from simulate.services.harness_versioning.run_warnings import _readiness_blocked
from simulate.services.hosted_harness import HostedHarnessError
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
            "http://lk.example.com",
            "ws://lk.example.com",
            "not-a-url",
            "wss://user:pass@lk.example.com",
            "wss://",
            "https://",
        ],
    )
    def test_create_serializer_rejects_invalid_livekit_url(self, bad_url):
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

    @pytest.mark.parametrize(
        "good_url", ["wss://project.livekit.cloud", "https://project.livekit.cloud"]
    )
    def test_create_edit_and_model_serializers_agree_on_livekit_urls(self, good_url):
        create_s = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload(
                provider="livekit_bridge",
                contact_number="",
                livekit_url=good_url,
                livekit_agent_name="my-agent",
            )
        )
        assert create_s.is_valid(), create_s.errors

        edit_s = AgentDefinitionEditRequestSerializer(data={"livekit_url": good_url})
        assert edit_s.is_valid(), edit_s.errors

        bad_model = AgentDefinitionSerializer(
            data={
                "agent_name": "LK",
                "agent_type": "voice",
                "provider": "livekit_bridge",
                "inbound": True,
                "description": "Hi",
                "livekit_url": "http://insecure.example.invalid",
            }
        )
        assert not bad_model.is_valid()
        assert "livekit_url" in bad_model.errors

    def test_edit_change_validation_preserves_legacy_ws_livekit_and_legacy_phone_when_unchanged(
        self,
    ):
        from rest_framework import serializers as drf_serializers

        legacy_lk_creds = SimpleNamespace(
            server_url="ws://self-hosted.example.com:7880"
        )
        legacy_lk_agent = SimpleNamespace(
            provider="livekit_bridge",
            contact_number="4155550199",
            active_version=SimpleNamespace(credentials=legacy_lk_creds),
            latest_version=None,
        )
        # Re-sending unchanged legacy ws:// URL and unchanged contact_number (or blank) succeeds.
        validate_agent_edit_changes(
            legacy_lk_agent,
            {
                "agent_name": "Renamed LK",
                "livekit_url": "ws://self-hosted.example.com:7880",
                "contact_number": "4155550199",
            },
        )
        validate_agent_edit_changes(
            legacy_lk_agent,
            {
                "agent_name": "Cleared LK",
                "contact_number": "",
            },
        )
        # Changing contact_number on LiveKit to a new invalid value fails (no LiveKit exemption).
        with pytest.raises(drf_serializers.ValidationError) as lk_phone_err:
            validate_agent_edit_changes(
                legacy_lk_agent,
                {"contact_number": "not-e164"},
            )
        assert "contact_number" in lk_phone_err.value.detail
        # Changing livekit_url to a new ws:// or http:// fails.
        with pytest.raises(drf_serializers.ValidationError) as lk_err:
            validate_agent_edit_changes(
                legacy_lk_agent,
                {"livekit_url": "http://new-insecure.example.com"},
            )
        assert "livekit_url" in lk_err.value.detail

        legacy_phone_agent = SimpleNamespace(
            provider="others",
            contact_number="4155550199",
            active_version=None,
            latest_version=None,
        )
        # Re-sending unchanged legacy non-E.164 phone number succeeds.
        validate_agent_edit_changes(
            legacy_phone_agent,
            {"agent_name": "Renamed Phone", "contact_number": "4155550199"},
        )
        # Changing phone number to a new non-E.164 value fails.
        with pytest.raises(drf_serializers.ValidationError) as phone_err:
            validate_agent_edit_changes(
                legacy_phone_agent,
                {"contact_number": "14155550199"},
            )
        assert "contact_number" in phone_err.value.detail

    @pytest.mark.parametrize(
        "bad_number",
        [
            "14155550199",
            "0412345678",
            "++14155550199",
            "+0123456789",
            "+1415abc0199",
            "+123456",
            "+1234567890123456",
        ],
    )
    def test_phone_validation_enforces_strict_e164_across_create_and_model(
        self, bad_number
    ):
        create_s = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload(contact_number=bad_number)
        )
        assert not create_s.is_valid()
        assert "E.164" in str(create_s.errors["contact_number"][0])

        model_s = AgentDefinitionSerializer(
            data={
                "agent_name": "Phone",
                "agent_type": "voice",
                "provider": "others",
                "inbound": True,
                "description": "Hi",
                "contact_number": bad_number,
            }
        )
        assert not model_s.is_valid()
        assert "E.164" in str(model_s.errors["contact_number"][0])

    def test_phone_validation_accepts_valid_e164_across_create_and_edit(self):
        ok_long = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload(contact_number="+44791112345678")
        )
        assert ok_long.is_valid(), ok_long.errors

        ok_edit = AgentDefinitionEditRequestSerializer(
            data={"contact_number": "+14155550199"}
        )
        assert ok_edit.is_valid(), ok_edit.errors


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

    def test_version_not_ready_message_says_a_version_being_read_is_still_being_read(
        self,
    ):
        reading = HarnessAgentVersionRuntime(
            preflight_status=Status.PENDING, preflight_report={"step": "reading"}
        )
        checking = HarnessAgentVersionRuntime(
            preflight_status=Status.PENDING, preflight_report={"step": "check"}
        )

        read_msg = version_not_ready_message(reading)
        check_msg = version_not_ready_message(checking)

        assert "is still being read, so nothing was built" in read_msg
        assert "once the read finishes" in read_msg
        assert "is still being checked, so nothing was built" in check_msg
        assert "once the check passes" in check_msg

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

    def test_retryable_unreachable_credential_probe_never_reads_as_rejected(self):
        checks = [
            {
                "id": "credentials_valid",
                "label": "Credentials accepted by provider",
                "status": "failed",
                "missing": ["VAPI_API_KEY"],
            }
        ]
        probe = [
            {
                "provider": "vapi",
                "aliases": ["VAPI_API_KEY"],
                "ok": False,
                "retryable": True,
                "message": "Couldn't reach Vapi (Timeout); try again",
            }
        ]
        report = _report(checks, [], probe, None)
        assert report["checks"][0]["reason_code"] == "unreachable"

        msg = preflight_failure_message(report)
        assert "rejected" not in msg.lower()
        assert "VAPI_API_KEY" in msg

        runtime = HarnessAgentVersionRuntime(
            preflight_status=Status.FAILED, preflight_report=report
        )
        failure = check_failure(runtime)
        assert failure is not None
        assert "rejected" not in failure["message"].lower()

    @pytest.mark.parametrize(
        "code",
        [
            "github_repository_not_found",
            "github_ref_not_found",
            "archive_source_not_found",
            "source_archive_too_large",
        ],
    )
    def test_source_error_codes_surface_fix_hint_and_are_non_retryable(self, code):
        runtime = HarnessAgentVersionRuntime(
            preflight_status=Status.FAILED,
            preflight_report={"error": code, "checks": []},
        )
        failure = check_failure(runtime)
        assert failure is not None
        assert failure["code"] == code
        assert failure["retryable"] is False
        assert "retry the check" not in failure["message"].lower()

    def test_readiness_blocked_catches_hosted_harness_error_and_propagates_bugs(self):
        env = SimpleNamespace(id=uuid.uuid4())
        pins = SimpleNamespace(
            agent_version=None,
            environment_version=None,
            suite_version=None,
            runtime=None,
        )
        with patch(
            "simulate.services.harness_readiness.select_for_run",
            side_effect=HostedHarnessError(
                "readiness_unavailable", "unavailable", status_code=503
            ),
        ):
            assert _readiness_blocked(env, pins, scenario_keys=["s1"], hidden=()) == 0

        with (
            patch(
                "simulate.services.harness_readiness.select_for_run",
                side_effect=RuntimeError("unexpected bug"),
            ),
            pytest.raises(RuntimeError, match="unexpected bug"),
        ):
            _readiness_blocked(env, pins, scenario_keys=["s1"], hidden=())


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
            description="Answer incoming calls.",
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


class TestGithub413RemedyCopy:
    def test_acquire_source_archive_github_413_advises_uploading_agent_folder(
        self, monkeypatch, settings
    ):
        from simulate.services.hosted_harness_gateway import acquire_source_archive

        settings.ALK_HOSTED_SOURCE_MAX_BYTES = 10

        def fake_checkout(_repo, _ref, dest, _token):
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "agent.py").write_text("print('hello world')\n", encoding="utf-8")

        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.github_checkout", fake_checkout
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.subprocess.run",
            lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="a" * 40 + "\n"),
        )

        with pytest.raises(HostedHarnessError) as exc_info:
            acquire_source_archive(
                uuid.uuid4(),
                uuid.uuid4(),
                {"kind": "github", "repository": "acme/monorepo", "ref": "main"},
                label="test-413",
            )

        exc = exc_info.value
        assert exc.code == "source_archive_too_large"
        assert exc.status_code == 413
        assert "github repository" in exc.message.lower()
        assert "agent's folder" in exc.message.lower()
        assert "from the upload" not in exc.message.lower()
        assert "compressed source exceeds" not in exc.message.lower()

    def test_store_source_archive_413_preserves_archive_upload_message(self, settings):
        import io

        from simulate.services.hosted_harness_gateway import store_source_archive

        settings.ALK_HOSTED_SOURCE_MAX_BYTES = 10
        org = SimpleNamespace(id=uuid.uuid4())

        with pytest.raises(HostedHarnessError) as exc_info:
            store_source_archive(
                org,
                [io.BytesIO(b"print('hello world')\n")],
                ["agent.py"],
                "my-agent",
            )

        exc = exc_info.value
        assert exc.code == "source_archive_too_large"
        assert exc.status_code == 413
        assert exc.message == "compressed source exceeds the hosted source limit"

    def test_preflight_checks_github_413_uses_github_fix_hint_and_archive_keeps_existing(
        self, monkeypatch
    ):
        from simulate.services.harness_provider import (
            _preflight_checks,
            run_preflight_checks,
        )

        github_err = HostedHarnessError(
            "source_archive_too_large",
            "The GitHub repository exceeds the hosted source size limit."
            " Upload only the agent's folder as an archive.",
            status_code=413,
        )
        archive_err = HostedHarnessError(
            "source_archive_too_large",
            "compressed source exceeds the hosted source limit",
            status_code=413,
        )

        github_source = next(
            c
            for c in _preflight_checks("github", github_err, 0, [], [], [])
            if c["id"] == "source"
        )
        assert github_source["status"] == "failed"
        assert github_source["detail"] == github_err.message
        assert "agent's folder" in github_source["fix"].lower()
        assert "from the upload" not in github_source["fix"].lower()

        archive_source = next(
            c
            for c in _preflight_checks("archive", archive_err, 0, [], [], [])
            if c["id"] == "source"
        )
        assert archive_source["status"] == "failed"
        assert archive_source["detail"] == archive_err.message
        assert (
            archive_source["fix"]
            == "Remove dependencies, build output and recordings from the upload"
        )

        # End-to-end through run_preflight_checks when GitHub acquisition raises 413.
        monkeypatch.setattr(
            "simulate.services.harness_provider._source_inspection_enabled",
            lambda: True,
        )
        monkeypatch.setattr(
            "simulate.services.harness_provider._acquire_preflight_source_archive",
            lambda *_a, **_k: (_ for _ in ()).throw(github_err),
        )
        monkeypatch.setattr(
            "simulate.services.harness_provider._scan_required_env_spec",
            lambda *_a, **_k: ([], []),
        )
        monkeypatch.setattr(
            "simulate.services.harness_provider._preflight_credential_probe",
            lambda *_a, **_k: [],
        )
        checks, _readiness, _probe, source_error, _analysis = run_preflight_checks(
            SimpleNamespace(id=uuid.uuid4()),
            {
                "source": {
                    "kind": "github",
                    "repository": "acme/monorepo",
                    "ref": "main",
                    "subfolder": "agents/livekit",
                },
                "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
            },
            workspace_id=uuid.uuid4(),
        )
        assert source_error is github_err
        source_check = next(c for c in checks if c["id"] == "source")
        assert source_check["status"] == "failed"
        assert "github repository" in source_check["detail"].lower()
        assert "agent's folder" in source_check["fix"].lower()
        assert "from the upload" not in source_check["fix"].lower()

    def test_check_failure_and_preflight_failure_message_split_github_vs_archive_413(
        self,
    ):
        report = {"error": "source_archive_too_large", "checks": []}

        github_runtime = HarnessAgentVersionRuntime(
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            preflight_status=Status.FAILED,
            preflight_report=report,
        )
        github_failure = check_failure(github_runtime)
        assert github_failure is not None
        assert github_failure["code"] == "source_archive_too_large"
        assert github_failure["retryable"] is False
        assert "github repository" in github_failure["message"].lower()
        assert "agent's folder" in github_failure["message"].lower()
        assert "from the upload" not in github_failure["message"].lower()
        assert (
            preflight_failure_message(report, source_kind="github")
            == github_failure["message"]
        )

        archive_runtime = HarnessAgentVersionRuntime(
            source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
            preflight_status=Status.FAILED,
            preflight_report=report,
        )
        archive_failure = check_failure(archive_runtime)
        assert archive_failure is not None
        assert archive_failure["code"] == "source_archive_too_large"
        assert archive_failure["retryable"] is False
        assert archive_failure["message"] == (
            "The uploaded project archive is too large. Remove dependencies, build"
            " output, and recordings from the upload."
        )
        assert (
            preflight_failure_message(report, source_kind="archive")
            == archive_failure["message"]
        )
        assert preflight_failure_message(report) == archive_failure["message"]
