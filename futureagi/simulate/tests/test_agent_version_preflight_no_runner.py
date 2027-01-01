"""Tests for agent version preflight behavior when simulation_runner is excluded."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.services.agent_version_steps import check_failure
from simulate.services.harness_agent_versions import (
    SIMULATION_RUNNER_UNAVAILABLE_CODE,
    SIMULATION_RUNNER_UNAVAILABLE_MESSAGE,
    _schedule_preflight,
    create_agent_version,
    retry_preflight,
    simulation_runner_queue_excluded,
)
from simulate.services.sandbox_logs import build_version_preflight_sandbox_logs

Status = HarnessAgentVersionRuntime.PreflightStatus
SourceKind = HarnessAgentVersionRuntime.SourceKind
Trigger = HarnessAgentVersionRuntime.Trigger

CHAT_URL = "https://agent.example.test/v1/chat/completions"
NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
SCHEDULE_PREFLIGHT = "simulate.tasks.harness_agent_versions.schedule_agent_preflight"
SCHEDULE_DOCUMENT = (
    "simulate.tasks.harness_agent_versions.schedule_agent_document_reading"
)
START_WORKFLOW = "simulate.temporal.client.start_agent_version_workflow"


def _clear_setup_env(monkeypatch) -> None:
    for name in (
        "KUBERNETES_SERVICE_HOST",
        "FI_STANDALONE_INSTALL",
        "FI_EMBEDDED_TEMPORAL_WORKER",
        "TEMPORAL_EXCLUDED_QUEUES",
    ):
        monkeypatch.delenv(name, raising=False)


def _set_standalone_runner_excluded(monkeypatch) -> None:
    _clear_setup_env(monkeypatch)
    monkeypatch.setenv("FI_STANDALONE_INSTALL", "true")
    monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "true")
    monkeypatch.setenv("TEMPORAL_EXCLUDED_QUEUES", "simulation_runner")


def _set_non_standalone_worker_env(monkeypatch, topology: str) -> None:
    _clear_setup_env(monkeypatch)
    monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "false")
    if topology == "helm":
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
        monkeypatch.setenv(
            "TEMPORAL_EXCLUDED_QUEUES",
            "simulation_runner,simulation_runner_launch,simulation_runner_poll",
        )
    else:
        monkeypatch.setenv("TEMPORAL_EXCLUDED_QUEUES", "simulation_runner")


def _connect_chat_agent(auth_client, *, name: str | None = None) -> AgentDefinition:
    response = auth_client.post(
        "/simulate/agent-definitions/create/",
        {
            "agent_name": name or f"Chat Agent {uuid.uuid4().hex[:8]}",
            "agent_type": "text",
            "provider": "others",
            "websocket_url": CHAT_URL,
            "model": "gpt-4o-mini",
            "description": "Answer customer questions clearly.",
            "commit_message": "Connected from Agents",
            "inbound": True,
            "languages": ["en"],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    return AgentDefinition.objects.get(id=response.json()["agent"]["id"])


def test_simulation_runner_queue_excluded_env_matrix(monkeypatch):
    # Distributed backend (no env) and Distributed general worker (excludes
    # simulation_runner because a separate simulation-runner worker polls it).
    _clear_setup_env(monkeypatch)
    assert simulation_runner_queue_excluded() is False

    monkeypatch.setenv("TEMPORAL_EXCLUDED_QUEUES", "simulation_runner")
    assert simulation_runner_queue_excluded() is False

    monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "false")
    monkeypatch.setenv(
        "TEMPORAL_EXCLUDED_QUEUES", "exact_aggregation, simulation_runner"
    )
    assert simulation_runner_queue_excluded() is False

    # Helm general worker pod (kubelet sets KUBERNETES_SERVICE_HOST).
    _clear_setup_env(monkeypatch)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    monkeypatch.setenv(
        "TEMPORAL_EXCLUDED_QUEUES",
        "simulation_runner,simulation_runner_launch,simulation_runner_poll",
    )
    assert simulation_runner_queue_excluded() is False
    monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "true")
    monkeypatch.setenv("FI_STANDALONE_INSTALL", "true")
    assert simulation_runner_queue_excluded() is False

    # Standalone embedded worker (default unset or explicit exclusion).
    _clear_setup_env(monkeypatch)
    monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "true")
    assert simulation_runner_queue_excluded() is True

    monkeypatch.setenv(
        "TEMPORAL_EXCLUDED_QUEUES", "exact_aggregation, simulation_runner"
    )
    assert simulation_runner_queue_excluded() is True

    # Standalone split-worker mode (GRANIAN_WORKERS > 1 sets embedded=false while
    # FI_STANDALONE_INSTALL=true stays exported for the standalone worker).
    _clear_setup_env(monkeypatch)
    monkeypatch.setenv("FI_STANDALONE_INSTALL", "true")
    monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "false")
    assert simulation_runner_queue_excluded() is True

    monkeypatch.setenv("TEMPORAL_EXCLUDED_QUEUES", "simulation_runner")
    assert simulation_runner_queue_excluded() is True

    # Standalone opt-in (operator clears or omits simulation_runner from exclusions).
    monkeypatch.setenv("TEMPORAL_EXCLUDED_QUEUES", "")
    monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "true")
    assert simulation_runner_queue_excluded() is False

    monkeypatch.setenv("TEMPORAL_EXCLUDED_QUEUES", "exact_aggregation")
    assert simulation_runner_queue_excluded() is False


@pytest.mark.django_db
class TestAgentVersionPreflightWithoutRunner:
    def test_connect_v1_and_add_v2_settle_without_queueing_when_runner_excluded(
        self,
        auth_client,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        _set_standalone_runner_excluded(monkeypatch)

        with (
            patch(SCHEDULE_PREFLIGHT) as queued_preflight,
            patch(SCHEDULE_DOCUMENT) as queued_doc,
            patch(START_WORKFLOW) as started_workflow,
            patch(NUDGE),
            django_capture_on_commit_callbacks(execute=True),
        ):
            definition = _connect_chat_agent(auth_client)

        queued_preflight.assert_not_called()
        queued_doc.assert_not_called()
        started_workflow.assert_not_called()

        v1 = AgentVersion.objects.get(agent_definition=definition, version_number=1)
        runtime_v1 = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=v1
        )
        report_v1 = runtime_v1.preflight_report or {}
        assert runtime_v1.preflight_status == Status.PASSED
        assert v1.status == AgentVersion.StatusChoices.ACTIVE
        assert definition.active_version.id == v1.id
        assert check_failure(runtime_v1) is None
        assert report_v1["skipped"] is True
        assert report_v1["reason"] == SIMULATION_RUNNER_UNAVAILABLE_CODE
        assert report_v1["message"] == SIMULATION_RUNNER_UNAVAILABLE_MESSAGE

        preflight_res = auth_client.get(
            f"/simulate/agent-definitions/{definition.id}/build-preflight/"
        )
        assert preflight_res.status_code == status.HTTP_200_OK, preflight_res.content
        preflight_body = preflight_res.json()
        assert preflight_body["ok"] is True
        assert preflight_body["version_id"] == str(v1.id)
        version_check = next(
            check for check in preflight_body["checks"] if check["name"] == "version"
        )
        assert version_check["status"] == "ok"
        assert "still checking" not in version_check["message"].lower()
        assert "simulation_runner" in version_check["message"]

        logs_res = auth_client.get(
            f"/simulate/agent-definitions/{definition.id}/versions/{v1.id}/logs/"
        )
        assert logs_res.status_code == status.HTTP_200_OK, logs_res.content
        logs_body = logs_res.json()
        assert logs_body["available"] is True
        assert logs_body["live"] is False
        assert logs_body["sandbox_id"] == ""
        step_ids = [step["id"] for step in logs_body["steps"]]
        assert "start-sandbox" not in step_ids
        serialized_logs = json.dumps(logs_body)
        assert "Preflight sandbox started" not in serialized_logs
        assert SIMULATION_RUNNER_UNAVAILABLE_MESSAGE in serialized_logs

        with (
            patch(SCHEDULE_PREFLIGHT) as queued_preflight_v2,
            patch(SCHEDULE_DOCUMENT) as queued_doc_v2,
            patch(START_WORKFLOW) as started_workflow_v2,
            patch(NUDGE),
            django_capture_on_commit_callbacks(execute=True),
        ):
            v2_res = auth_client.post(
                f"/simulate/agent-definitions/{definition.id}/versions/change/",
                {"kind": "manual", "prompt": "Updated prompt for v2."},
                format="json",
            )

        assert v2_res.status_code == status.HTTP_202_ACCEPTED, v2_res.content
        queued_preflight_v2.assert_not_called()
        queued_doc_v2.assert_not_called()
        started_workflow_v2.assert_not_called()

        v2 = AgentVersion.objects.get(agent_definition=definition, version_number=2)
        runtime_v2 = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=v2
        )
        report_v2 = runtime_v2.preflight_report or {}
        assert runtime_v2.preflight_status == Status.PASSED
        assert v2.status == AgentVersion.StatusChoices.DRAFT
        assert definition.active_version.id == v1.id
        assert report_v2["skipped"] is True
        assert report_v2["reason"] == SIMULATION_RUNNER_UNAVAILABLE_CODE

        v2_preflight_res = auth_client.get(
            f"/simulate/agent-definitions/{definition.id}/build-preflight/",
            {"version_id": str(v2.id)},
        )
        assert v2_preflight_res.status_code == status.HTTP_200_OK
        assert v2_preflight_res.json()["ok"] is True

        promote_res = auth_client.post(
            f"/simulate/agent-definitions/{definition.id}/versions/{v2.id}/production/",
            {},
            format="json",
        )
        assert promote_res.status_code == status.HTTP_200_OK, promote_res.content
        v2.refresh_from_db()
        assert v2.status == AgentVersion.StatusChoices.ACTIVE

        v2_logs = build_version_preflight_sandbox_logs(v2)
        assert v2_logs["live"] is False
        assert "Preflight sandbox started" not in json.dumps(v2_logs)
        assert SIMULATION_RUNNER_UNAVAILABLE_MESSAGE in json.dumps(v2_logs)

    def test_runner_available_preserves_preflight_queueing_and_pending_status(
        self,
        auth_client,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        _clear_setup_env(monkeypatch)
        monkeypatch.setenv("FI_STANDALONE_INSTALL", "true")
        monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "true")
        monkeypatch.setenv("TEMPORAL_EXCLUDED_QUEUES", "")

        with (
            patch(SCHEDULE_PREFLIGHT) as queued_preflight,
            patch(SCHEDULE_DOCUMENT) as queued_doc,
            patch(START_WORKFLOW) as started_workflow,
            django_capture_on_commit_callbacks(execute=True),
        ):
            definition = _connect_chat_agent(auth_client)

        v1 = AgentVersion.objects.get(agent_definition=definition, version_number=1)
        queued_preflight.assert_called_once_with(v1.id)
        queued_doc.assert_not_called()
        started_workflow.assert_not_called()

        runtime_v1 = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=v1
        )
        assert runtime_v1.preflight_status == Status.PENDING
        assert v1.status == AgentVersion.StatusChoices.DRAFT

        preflight_res = auth_client.get(
            f"/simulate/agent-definitions/{definition.id}/build-preflight/"
        )
        assert preflight_res.status_code == status.HTTP_200_OK
        body = preflight_res.json()
        assert body["ok"] is False
        version_check = next(
            check for check in body["checks"] if check["name"] == "version"
        )
        assert version_check["status"] == "in_progress"
        assert "still checking" in version_check["message"]

        live_logs = build_version_preflight_sandbox_logs(v1)
        assert live_logs["live"] is True
        assert "Preflight sandbox started" not in json.dumps(live_logs)
        assert "Preflight check queued" in json.dumps(live_logs)

    @pytest.mark.parametrize("topology", ["distributed", "helm"])
    def test_distributed_and_helm_general_worker_still_queues_preflight(
        self,
        auth_client,
        monkeypatch,
        django_capture_on_commit_callbacks,
        topology,
    ):
        """A Distributed/Helm general worker sets TEMPORAL_EXCLUDED_QUEUES to
        delegate simulation_runner to its own deployment; creating a version
        there must still queue preflight instead of bypassing it."""
        _set_non_standalone_worker_env(monkeypatch, topology)

        with (
            patch(SCHEDULE_PREFLIGHT) as queued_preflight,
            patch(SCHEDULE_DOCUMENT) as queued_doc,
            patch(START_WORKFLOW) as started_workflow,
            django_capture_on_commit_callbacks(execute=True),
        ):
            definition = _connect_chat_agent(auth_client)

        v1 = AgentVersion.objects.get(agent_definition=definition, version_number=1)
        queued_preflight.assert_called_once_with(v1.id)
        queued_doc.assert_not_called()
        started_workflow.assert_not_called()

        runtime_v1 = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=v1
        )
        assert runtime_v1.preflight_status == Status.PENDING
        assert v1.status == AgentVersion.StatusChoices.DRAFT

        live_logs = build_version_preflight_sandbox_logs(v1)
        assert live_logs["live"] is True
        assert "Preflight check queued" in json.dumps(live_logs)
        assert SIMULATION_RUNNER_UNAVAILABLE_MESSAGE not in json.dumps(live_logs)

    @pytest.mark.parametrize("topology", ["distributed", "helm"])
    def test_distributed_and_helm_github_poller_still_starts_workflow(
        self,
        organization,
        workspace,
        settings,
        monkeypatch,
        django_capture_on_commit_callbacks,
        topology,
    ):
        """When the Distributed/Helm general worker runs the GitHub source
        poller with TEMPORAL_EXCLUDED_QUEUES=simulation_runner, new code
        versions must still start the simulation_runner workflow instead of
        being marked passed or permanently failed."""
        settings.HARNESS_VERSIONING_ENABLED = True
        _set_non_standalone_worker_env(monkeypatch, topology)
        agent = AgentDefinition.objects.create(
            agent_name=f"Polled GitHub agent ({topology})",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )

        with (
            patch(
                "simulate.services.agent_version_steps.workflow_applies_to",
                return_value=True,
            ),
            patch(START_WORKFLOW) as started_workflow,
            patch(SCHEDULE_PREFLIGHT) as queued_preflight,
            django_capture_on_commit_callbacks(execute=True),
        ):
            version = create_agent_version(
                agent,
                parent=None,
                env=None,
                source={
                    "kind": "github",
                    "repository": "acme/support-bot",
                    "ref": "main",
                    "commit_sha": "c" * 40,
                    "visibility": "public",
                },
                prompt="You help.",
                agent_payload={"connector": "auto", "config": {}},
                trigger=Trigger.SYNC,
            )

        started_workflow.assert_called_once_with(str(version.id))
        queued_preflight.assert_not_called()

        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=version
        )
        assert runtime.preflight_status == Status.PENDING
        assert check_failure(runtime) is None

    def test_workflow_version_fails_honestly_without_enqueueing_when_runner_excluded(
        self,
        organization,
        workspace,
        monkeypatch,
    ):
        _set_standalone_runner_excluded(monkeypatch)
        agent = AgentDefinition.objects.create(
            agent_name="Code agent no runner",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            version_number=1,
            version_name="v1",
            configuration_snapshot={},
            commit_message="Connected from GitHub",
            organization=organization,
            workspace=workspace,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + "a" * 64,
            source_kind=SourceKind.GITHUB,
            source={"repository": "acme/support-bot"},
            preflight_status=Status.PENDING,
            check_started_at=timezone.now(),
            trigger=Trigger.CONNECT,
        )

        with (
            patch(
                "simulate.services.agent_version_steps.workflow_applies_to",
                return_value=True,
            ),
            patch(START_WORKFLOW) as started_workflow,
            patch(SCHEDULE_PREFLIGHT) as queued_preflight,
        ):
            _schedule_preflight(version.id)

        started_workflow.assert_not_called()
        queued_preflight.assert_not_called()

        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=version
        )
        assert runtime.preflight_status == Status.FAILED
        failure = check_failure(runtime)
        assert failure is not None
        assert failure["code"] == SIMULATION_RUNNER_UNAVAILABLE_CODE
        assert failure["message"] == SIMULATION_RUNNER_UNAVAILABLE_MESSAGE
        assert failure["retryable"] is False

        logs = build_version_preflight_sandbox_logs(version)
        assert logs["live"] is False
        assert "start-sandbox" not in [step["id"] for step in logs["steps"]]
        assert "fetch-source" not in [step["id"] for step in logs["steps"]]
        assert "Preflight sandbox started" not in json.dumps(logs)
        assert SIMULATION_RUNNER_UNAVAILABLE_MESSAGE in json.dumps(logs)

    def test_existing_pending_version_logs_and_retry_when_runner_excluded(
        self,
        organization,
        workspace,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        _set_standalone_runner_excluded(monkeypatch)
        agent = AgentDefinition.objects.create(
            agent_name="Previously pending chat agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            provider="others",
            websocket_url=CHAT_URL,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            version_number=1,
            version_name="v1",
            status=AgentVersion.StatusChoices.DRAFT,
            configuration_snapshot={},
            commit_message="Connected from Agents",
            organization=organization,
            workspace=workspace,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + "b" * 64,
            source_kind=SourceKind.PROVIDER,
            source={},
            agent_payload={
                "connector": "http",
                "mode": "connect_only",
                "definition_owner": "connected",
                "config": {"url": CHAT_URL},
            },
            preflight_status=Status.PENDING,
            check_started_at=timezone.now() - timedelta(hours=2),
            trigger=Trigger.CONNECT,
        )

        pending_logs = build_version_preflight_sandbox_logs(version)
        reason = pending_logs["unavailable_reason"]
        assert pending_logs["available"] is False
        assert pending_logs["live"] is False
        assert reason == SIMULATION_RUNNER_UNAVAILABLE_MESSAGE
        assert "Preflight sandbox started" not in json.dumps(pending_logs)

        with (
            patch(SCHEDULE_PREFLIGHT) as queued_preflight,
            patch(NUDGE),
            django_capture_on_commit_callbacks(execute=True),
        ):
            retry_preflight(version)

        queued_preflight.assert_not_called()
        version.refresh_from_db()
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=version
        )
        assert runtime.preflight_status == Status.PASSED
        assert version.status == AgentVersion.StatusChoices.ACTIVE
