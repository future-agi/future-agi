"""Tests for LV-B11: run-plan conversations, readiness_lines, blockers, and single-field PATCH."""

from __future__ import annotations

import copy
import uuid

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from accounts.models import Organization, Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.constants.live_view import ReadinessLineStatus
from simulate.constants.run_plan import RunPlanBlockerCode, RunPlanEditableField
from simulate.models import (
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HostedHarnessJob,
)
from simulate.serializers.harness_environment import HarnessRunPlanSerializer
from simulate.services.harness_readiness.catalogue import CATALOGUE
from simulate.tests.test_harness_affected_scenarios import (
    LOOKUP_KEYS,
    REFUND_KEYS,
    _ten_certified,
)
from simulate.tests.test_harness_readiness import (
    PRODUCTION_ONLY,
    _built,
    _certify,
    _stopped,
    _with_a2,
)
from simulate.tests.test_harness_readiness import (
    _environment as _readiness_environment,
)
from simulate.tests.test_harness_readiness import (  # noqa: F401 - fixtures
    scheduled as scheduled,
)
from simulate.tests.test_harness_readiness import (  # noqa: F401 - fixtures
    storage as storage,
)
from simulate.tests.test_harness_versioning_assembly import _row

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]

BASE = "/simulate/api/harness-environments"


def _run_plan(client, environment_id, **params):
    return client.get(f"{BASE}/{environment_id}/run-plan/", params or None)


def _patch_env(client, environment_id, body):
    return client.patch(f"{BASE}/{environment_id}/", body, format="json")


def _set_preflight(environment, *, status="failed", report):
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=environment.agent_version_id
    ).update(preflight_status=status, preflight_report=report)
    cache.clear()


def _with_rich_agent_settings(environment):
    payload = copy.deepcopy(environment.payload or {})
    payload["source"] = {
        "kind": "github",
        "repository": "acme/support-agent",
        "ref": "main",
    }
    payload["agent"] = {
        "connector": "auto",
        "mode": "environment_backed",
        "call_direction": "inbound",
        "config": {
            "model": "gpt-4o",
            "port": 8000,
            "target_speaks_first": True,
            "start_command": "python legacy.py",
            "session_id": "legacy_session",
            "headers": {"X-Env": "staging"},
        },
        "secret_refs": {"OPENAI_API_KEY": "env:OPENAI_API_KEY"},
    }
    payload["runtime"] = {"cpu_units": 2, "memory_mb": 2048}
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        name="Support Agent Env",
        payload=payload,
    )
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=environment.agent_version_id
    )
    runtime.agent_payload = {
        "connector": "auto",
        "mode": "environment_backed",
        "call_direction": "inbound",
        "config": {
            "model": "gpt-4o",
            "port": 8000,
            "target_speaks_first": True,
            "start_command": "python legacy.py",
            "session_id": "legacy_session",
            "headers": {"X-Env": "staging"},
        },
        "source_access": {"visibility": "private", "installation_id": "inst-42"},
    }
    runtime.save(update_fields=["agent_payload", "updated_at"])
    environment.refresh_from_db()
    cache.clear()
    return environment


class TestRunPlanConversationsAndTrials:
    def test_default_and_explicit_trials_multiply_runnable_scenarios(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-trials")

        default_resp = _run_plan(auth_client, environment.id)
        assert default_resp.status_code == 200, default_resp.content
        default_body = default_resp.json()
        assert default_body["conversations"] == 10
        assert HarnessRunPlanSerializer(data=default_body).is_valid(), (
            HarnessRunPlanSerializer(data=default_body).errors
        )

        three_trials = _run_plan(auth_client, environment.id, trials=3)
        assert three_trials.status_code == 200, three_trials.content
        assert three_trials.json()["conversations"] == 30

        max_trials = _run_plan(auth_client, environment.id, trials=20)
        assert max_trials.status_code == 200, max_trials.content
        assert max_trials.json()["conversations"] == 200

    def test_conversations_uses_post_hold_runnable_count_never_pre_hold(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-held-back")
        _built(environment, contract=PRODUCTION_ONLY)
        cache.clear()

        response = _run_plan(auth_client, environment.id, trials=3)

        assert response.status_code == 200, response.content
        body = response.json()
        # 4 of 10 scenarios need production-only issue_refund -> 6 runnable * 3 trials = 18 (not 30).
        assert body["runnable"] is True
        assert body["conversations"] == 6 * 3
        assert len(body["blocked_tools"]) == 1

    def test_conversations_zero_when_all_selected_scenarios_held_back(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-all-held")
        _built(environment, contract=PRODUCTION_ONLY)
        cache.clear()

        response = _run_plan(
            auth_client,
            environment.id,
            scenario_keys=",".join(REFUND_KEYS),
            trials=4,
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["runnable"] is False
        assert body["blocked_code"] == "production_only"
        assert body["conversations"] == 0

    def test_conversations_respects_explicit_scenario_keys_subset(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-subset")

        response = _run_plan(
            auth_client,
            environment.id,
            scenario_keys=",".join(LOOKUP_KEYS[:2]),
            trials=5,
        )

        assert response.status_code == 200, response.content
        assert response.json()["conversations"] == 10

    def test_conversations_versioning_off_excludes_held_back_scenarios(
        self, auth_client, user, workspace, storage, settings
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-ver-off")
        _built(environment, contract=PRODUCTION_ONLY)
        settings.HARNESS_VERSIONING_ENABLED = False
        cache.clear()

        response = _run_plan(auth_client, environment.id, trials=4)

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["conversations"] == 6 * 4
        checks = {line["check"]: line for line in body["readiness_lines"]}
        assert "cancel" in checks
        assert checks["cancel"]["detail"].startswith("Run can be stopped")

    @pytest.mark.parametrize("bad_trials", ["0", "21", "-1", "abc"])
    def test_invalid_trials_rejected(
        self, auth_client, user, workspace, storage, bad_trials
    ):
        environment = _ten_certified(
            user, workspace, storage, f"rpb-bad-trials-{bad_trials}"
        )

        response = _run_plan(auth_client, environment.id, trials=bad_trials)

        assert response.status_code == 400

    def test_run_plan_is_strictly_read_only(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-readonly")

        with CaptureQueriesContext(connection) as queries:
            response = _run_plan(auth_client, environment.id, trials=2)

        assert response.status_code == 200, response.content
        writes = [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        assert writes == []

    def test_run_plan_cross_org_returns_404(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-org-get")
        other_org = Organization.objects.create(name="Other Org Run Plan")
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            organization=other_org
        )

        response = _run_plan(auth_client, environment.id, trials=2)

        assert response.status_code == 404


class TestRunPlanReadinessLines:
    def test_readiness_lines_sourced_from_catalogue_excluding_cost(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-lines")

        response = _run_plan(auth_client, environment.id)

        assert response.status_code == 200, response.content
        lines = response.json()["readiness_lines"]
        expected_checks = [
            capability.id for capability in CATALOGUE if capability.area is not None
        ]
        assert [line["check"] for line in lines] == expected_checks
        assert "cost" not in [line["check"] for line in lines]
        valid_statuses = set(ReadinessLineStatus.values)
        for line in lines:
            assert line["status"] in valid_statuses
            assert isinstance(line["detail"], str)

    def test_cancel_readiness_line_reflects_untested_supported_and_partial(
        self, auth_client, user, workspace, storage
    ):
        environment = _readiness_environment(user, workspace, storage, "rpb-cancel")
        _certify(environment, storage)

        untested_lines = {
            line["check"]: line
            for line in _run_plan(auth_client, environment.id).json()["readiness_lines"]
        }
        assert untested_lines["cancel"]["status"] == ReadinessLineStatus.UNTESTED
        assert untested_lines["cancel"]["detail"].startswith("Run can be stopped")

        _stopped(environment, key="stop-ok", verified=True)
        cache.clear()
        supported_lines = {
            line["check"]: line
            for line in _run_plan(auth_client, environment.id).json()["readiness_lines"]
        }
        assert supported_lines["cancel"]["status"] == ReadinessLineStatus.SUPPORTED
        assert supported_lines["cancel"]["detail"].startswith("Run can be stopped")

        remote_env, remote_a2 = _with_a2(user, workspace, storage, "rpb-cancel-remote")
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=remote_a2
        )
        runtime.agent_payload = {
            **(runtime.agent_payload or {}),
            "source_access": {"kind": "remote"},
        }
        runtime.save(update_fields=["agent_payload"])
        HostedHarnessJob.no_workspace_objects.filter(id=remote_env.id).update(
            agent_version=remote_a2
        )
        remote_env.refresh_from_db()
        _stopped(remote_env, key="stop-remote", verified=True, agent=remote_a2)
        cache.clear()

        partial_lines = {
            line["check"]: line
            for line in _run_plan(auth_client, remote_env.id).json()["readiness_lines"]
        }
        assert partial_lines["cancel"]["status"] == ReadinessLineStatus.PARTIAL
        assert partial_lines["cancel"]["detail"].startswith("Run can be stopped")


class TestRunPlanBlockers:
    def test_healthy_environment_returns_no_blockers(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-healthy")

        response = _run_plan(auth_client, environment.id)

        assert response.status_code == 200, response.content
        assert response.json()["blockers"] == []

    def test_runtime_native_command_missing_maps_to_start_command(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-cmd-missing")
        _set_preflight(
            environment,
            report={
                "error": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
                "checks": [
                    {
                        "id": "packaging",
                        "label": "Packaging",
                        "status": "failed",
                        "code": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
                    }
                ],
            },
        )

        response = _run_plan(auth_client, environment.id, trials=3)

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["conversations"] == 0
        assert len(body["blockers"]) == 1
        blocker = body["blockers"][0]
        assert blocker["code"] == RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING
        assert blocker["field"] == RunPlanEditableField.START_COMMAND
        assert blocker["message"]
        assert blocker["fix"]
        lines = {line["check"]: line for line in body["readiness_lines"]}
        assert lines["start"]["status"] == ReadinessLineStatus.BLOCKED

    def test_continuity_failure_maps_to_session_id(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-continuity")
        _set_preflight(
            environment,
            report={
                "checks": [
                    {
                        "id": "continuity",
                        "label": "Continuity",
                        "status": "failed",
                        "detail": "Turn 2 arrived without turn 1 session",
                    }
                ]
            },
        )

        response = _run_plan(auth_client, environment.id, trials=2)

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["conversations"] == 0
        assert len(body["blockers"]) == 1
        blocker = body["blockers"][0]
        assert blocker["code"] == RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING
        assert blocker["field"] == RunPlanEditableField.SESSION_ID
        assert blocker["message"]
        assert blocker["fix"]
        lines = {line["check"]: line for line in body["readiness_lines"]}
        assert lines["continuity"]["status"] == ReadinessLineStatus.BLOCKED

    def test_target_runtime_configuration_missing_includes_var_names_only(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-deferred-cfg")
        _set_preflight(
            environment,
            report={
                "error": RunPlanBlockerCode.TARGET_RUNTIME_CONFIGURATION_MISSING.value,
                "checks": [
                    {
                        "id": "runtime_config",
                        "status": "failed",
                        "code": RunPlanBlockerCode.TARGET_RUNTIME_CONFIGURATION_MISSING.value,
                        "missing": [
                            "STORE_API_URL",
                            "AGENT_MODE",
                            "SECRET=should-not-leak",
                        ],
                    }
                ],
            },
        )

        response = _run_plan(auth_client, environment.id, trials=2)

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["conversations"] == 0
        assert len(body["blockers"]) == 1
        blocker = body["blockers"][0]
        assert (
            blocker["code"] == RunPlanBlockerCode.TARGET_RUNTIME_CONFIGURATION_MISSING
        )
        assert blocker["field"] is None
        assert "AGENT_MODE" in blocker["message"]
        assert "STORE_API_URL" in blocker["message"]
        assert "should-not-leak" not in blocker["message"]

    @pytest.mark.parametrize(
        ("source_kind", "expected_code"),
        [
            ("bundle_error", RunPlanBlockerCode.ENGINE_UNSUPPORTED),
            ("job_failure", RunPlanBlockerCode.RUNTIME_UNSUPPORTED),
        ],
    )
    def test_engine_and_runtime_unsupported_mapped(
        self, auth_client, user, workspace, storage, source_kind, expected_code
    ):
        environment = _ten_certified(
            user, workspace, storage, f"rpb-{expected_code.value}"
        )
        if source_kind == "bundle_error":
            bundle = _row(environment)
            HarnessAssembledBundle._base_manager.filter(id=bundle.id).update(
                state=HarnessAssembledBundle.State.FAILED,
                error={
                    "code": "authoring_runtime_validation_failed",
                    "message": f"preflight/{expected_code.value} (world-db): unsupported",
                },
            )
        else:
            HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
                failure={
                    "code": expected_code.value,
                    "message": "This scenario bundle has no executable agent.",
                }
            )
        cache.clear()

        response = _run_plan(auth_client, environment.id, trials=3)

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["conversations"] == 0
        assert len(body["blockers"]) == 1
        blocker = body["blockers"][0]
        assert blocker["code"] == expected_code
        assert blocker["field"] is None
        assert blocker["message"]
        assert blocker["fix"]

    def test_multiple_blockers_deduplicated_in_ladder_order(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-multi-blockers")
        _set_preflight(
            environment,
            report={
                "error": RunPlanBlockerCode.ENGINE_UNSUPPORTED.value,
                "checks": [
                    {
                        "id": "continuity",
                        "status": "failed",
                        "code": "continuity_failed",
                    },
                    {
                        "id": "packaging",
                        "status": "failed",
                        "code": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
                    },
                ],
                "findings": [
                    {
                        "code": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
                        "blocking": True,
                    }
                ],
            },
        )

        response = _run_plan(auth_client, environment.id)

        assert response.status_code == 200, response.content
        codes = [blocker["code"] for blocker in response.json()["blockers"]]
        assert codes == [
            RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING,
            RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING,
            RunPlanBlockerCode.ENGINE_UNSUPPORTED,
        ]


class TestSingleFieldBlockerPatch:
    def test_patch_start_command_updates_only_start_command(
        self, auth_client, user, workspace, storage
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-patch-cmd")
        )
        before_payload = copy.deepcopy(environment.payload)
        before_runtime = copy.deepcopy(
            HarnessAgentVersionRuntime.no_workspace_objects.get(
                agent_version_id=environment.agent_version_id
            ).agent_payload
        )

        response = _patch_env(
            auth_client,
            environment.id,
            {RunPlanEditableField.START_COMMAND.value: "uvicorn app:app --port 8000"},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["overview"]["name"] == "Support Agent Env"
        assert (
            body["settings"]["agent"]["config"][RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 8000"
        )
        assert (
            body["settings"]["agent"]["config"][RunPlanEditableField.SESSION_ID]
            == "legacy_session"
        )
        assert body["settings"]["agent"]["config"]["model"] == "gpt-4o"
        assert body["settings"]["agent"]["config"]["port"] == 8000
        assert body["settings"]["agent"]["config"]["target_speaks_first"] is True
        assert body["settings"]["agent"]["config"]["headers"] == {"X-Env": "staging"}

        environment.refresh_from_db()
        expected_payload = copy.deepcopy(before_payload)
        expected_payload["agent"]["config"][RunPlanEditableField.START_COMMAND] = (
            "uvicorn app:app --port 8000"
        )
        assert environment.name == "Support Agent Env"
        assert environment.payload == expected_payload

        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=environment.agent_version_id
        )
        expected_runtime = copy.deepcopy(before_runtime)
        expected_runtime["config"][RunPlanEditableField.START_COMMAND] = (
            "uvicorn app:app --port 8000"
        )
        assert runtime.agent_payload == expected_runtime

    def test_patch_session_id_updates_only_session_id(
        self, auth_client, user, workspace, storage
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-patch-session")
        )
        before_payload = copy.deepcopy(environment.payload)
        before_runtime = copy.deepcopy(
            HarnessAgentVersionRuntime.no_workspace_objects.get(
                agent_version_id=environment.agent_version_id
            ).agent_payload
        )

        response = _patch_env(
            auth_client,
            environment.id,
            {RunPlanEditableField.SESSION_ID.value: "thread_id"},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert (
            body["settings"]["agent"]["config"][RunPlanEditableField.SESSION_ID]
            == "thread_id"
        )
        assert (
            body["settings"]["agent"]["config"][RunPlanEditableField.START_COMMAND]
            == "python legacy.py"
        )

        environment.refresh_from_db()
        expected_payload = copy.deepcopy(before_payload)
        expected_payload["agent"]["config"][RunPlanEditableField.SESSION_ID] = (
            "thread_id"
        )
        assert environment.payload == expected_payload

        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=environment.agent_version_id
        )
        expected_runtime = copy.deepcopy(before_runtime)
        expected_runtime["config"][RunPlanEditableField.SESSION_ID] = "thread_id"
        assert runtime.agent_payload == expected_runtime

    def test_sequential_start_command_then_session_id_patch_preserves_both(
        self, auth_client, user, workspace, storage
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-patch-ladder")
        )

        first = _patch_env(
            auth_client,
            environment.id,
            {RunPlanEditableField.START_COMMAND.value: "python server.py"},
        )
        second = _patch_env(
            auth_client,
            environment.id,
            {RunPlanEditableField.SESSION_ID.value: "conversation_id"},
        )

        assert first.status_code == 200, first.content
        assert second.status_code == 200, second.content
        config = second.json()["settings"]["agent"]["config"]
        assert config[RunPlanEditableField.START_COMMAND] == "python server.py"
        assert config[RunPlanEditableField.SESSION_ID] == "conversation_id"
        assert config["model"] == "gpt-4o"
        assert config["port"] == 8000

    def test_rename_patch_keeps_agent_config_untouched(
        self, auth_client, user, workspace, storage
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-patch-rename")
        )
        before_payload = copy.deepcopy(environment.payload)

        response = _patch_env(auth_client, environment.id, {"name": "Renamed Env"})

        assert response.status_code == 200, response.content
        environment.refresh_from_db()
        assert environment.name == "Renamed Env"
        assert environment.payload == before_payload

    @pytest.mark.parametrize(
        "bad_body",
        [
            {},
            {RunPlanEditableField.START_COMMAND.value: "   "},
            {RunPlanEditableField.SESSION_ID.value: ""},
            {"name": "   "},
            {"connector": "vapi"},
            {"model": "gpt-3.5"},
        ],
    )
    def test_patch_rejects_empty_blank_and_unknown_fields(
        self, auth_client, user, workspace, storage, bad_body
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(
                user, workspace, storage, f"rpb-patch-bad-{uuid.uuid4().hex[:6]}"
            )
        )
        before_payload = copy.deepcopy(environment.payload)

        response = _patch_env(auth_client, environment.id, bad_body)

        assert response.status_code == 400
        environment.refresh_from_db()
        assert environment.payload == before_payload

    def test_viewer_denied_on_patch_but_allowed_on_run_plan(
        self, user, organization, workspace, storage
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-viewer")
        )
        before_payload = copy.deepcopy(environment.payload)
        viewer = _viewer_client(organization, workspace)

        plan_response = _run_plan(viewer, environment.id, trials=2)
        assert plan_response.status_code == 200, plan_response.content
        assert plan_response.json()["conversations"] == 20

        patch_cmd = _patch_env(
            viewer,
            environment.id,
            {RunPlanEditableField.START_COMMAND.value: "python hacked.py"},
        )
        patch_session = _patch_env(
            viewer,
            environment.id,
            {RunPlanEditableField.SESSION_ID.value: "hacked_session"},
        )

        assert patch_cmd.status_code == 403
        assert patch_cmd.json()["code"] == "viewer_read_only"
        assert patch_session.status_code == 403
        assert patch_session.json()["code"] == "viewer_read_only"
        environment.refresh_from_db()
        assert environment.payload == before_payload

    def test_unauthenticated_denied_on_patch(self, user, workspace, storage):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-unauth")
        )
        anonymous = APIClient()

        response = _patch_env(
            anonymous,
            environment.id,
            {RunPlanEditableField.START_COMMAND.value: "python app.py"},
        )

        assert response.status_code in (401, 403)

    def test_cross_org_patch_returns_404_without_mutating(
        self, auth_client, user, workspace, storage
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-cross-org")
        )
        before_payload = copy.deepcopy(environment.payload)
        other_org = Organization.objects.create(name="Other Org Patch")
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            organization=other_org
        )

        response = _patch_env(
            auth_client,
            environment.id,
            {RunPlanEditableField.START_COMMAND.value: "python cross_org.py"},
        )

        assert response.status_code == 404
        environment.refresh_from_db()
        assert environment.payload == before_payload

    def test_cross_workspace_patch_returns_404_without_mutating(
        self, auth_client, user, workspace, storage
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-cross-ws")
        )
        before_payload = copy.deepcopy(environment.payload)
        other_workspace = Workspace.objects.create(
            name="Other Workspace Patch",
            organization=workspace.organization,
            is_active=True,
            created_by=user,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            workspace=other_workspace
        )

        response = _patch_env(
            auth_client,
            environment.id,
            {RunPlanEditableField.SESSION_ID.value: "cross_ws_session"},
        )

        assert response.status_code == 404
        environment.refresh_from_db()
        assert environment.payload == before_payload

    def test_cross_org_run_plan_returns_404(
        self, auth_client, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "rpb-plan-cross-org")
        other_org = Organization.objects.create(name="Other Org Plan")
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            organization=other_org
        )

        response = _run_plan(auth_client, environment.id)

        assert response.status_code == 404

    def test_patch_agent_field_on_design_job_returns_404(
        self, auth_client, user, workspace, storage
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-design-job")
        )
        design_payload = copy.deepcopy(environment.payload)
        design_payload["metadata"] = {"design": {"mode": "draft"}}
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload=design_payload
        )

        agent_response = _patch_env(
            auth_client,
            environment.id,
            {RunPlanEditableField.START_COMMAND.value: "uvicorn app:app"},
        )
        assert agent_response.status_code == 404

        rename_response = _patch_env(
            auth_client,
            environment.id,
            {"name": "Renamed Design"},
        )
        assert rename_response.status_code == 200, rename_response.content
        environment.refresh_from_db()
        assert environment.name == "Renamed Design"
