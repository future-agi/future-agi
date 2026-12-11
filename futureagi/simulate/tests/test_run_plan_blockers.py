"""Tests for LV-B11: run-plan conversations, readiness_lines, blockers, and single-field PATCH."""

from __future__ import annotations

import copy
import json
import threading
import uuid

import pytest
from django.core.cache import cache
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from accounts.models import Organization, Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.constants.live_view import ReadinessLineStatus
from simulate.constants.run_plan import RunPlanBlockerCode, RunPlanEditableField
from simulate.models import (
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HostedHarnessJob,
)
from simulate.serializers.harness_environment import HarnessRunPlanSerializer
from simulate.services.harness_agent_versions import create_agent_version
from simulate.services.harness_readiness.catalogue import CATALOGUE
from simulate.services.hosted_harness import create_selected_harness_run
from simulate.tests.harness_validation import prove_pair, settle_validations
from simulate.tests.test_harness_affected_scenarios import (
    LOOKUP_KEYS,
    REFUND_KEYS,
    _ten_certified,
)
from simulate.tests.test_harness_agent_versions import (
    _preflight,
    _shared,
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


def _rich_agent_config() -> dict:
    return {
        "model": "gpt-4o",
        "port": 8000,
        "target_speaks_first": True,
        "start_command": "python legacy.py",
        "session_id": "legacy_session",
        "headers": {"X-Env": "staging"},
    }


def _with_rich_agent_settings(environment):
    payload = copy.deepcopy(environment.payload or {})
    existing_agent = payload.get("agent") or {}
    payload["source"] = {
        "kind": "github",
        "repository": "acme/support-agent",
        "ref": "main",
    }
    payload["agent"] = {
        "connector": "auto",
        "mode": "environment_backed",
        "call_direction": "inbound",
        "config": _rich_agent_config(),
        "secret_refs": dict(existing_agent.get("secret_refs") or {}),
    }
    payload["runtime"] = {
        "max_duration_seconds": 600,
        **(payload.get("runtime") or {}),
        "cpu_units": 2,
        "memory_mb": 2048,
    }
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        name="Support Agent Env",
        payload=payload,
    )
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=environment.agent_version_id
    )
    runtime.agent_payload = {
        **(runtime.agent_payload or {}),
        "connector": "auto",
        "mode": "environment_backed",
        "call_direction": "inbound",
        "config": _rich_agent_config(),
        "source_access": {"visibility": "private", "installation_id": "inst-42"},
    }
    runtime.save(update_fields=["agent_payload", "updated_at"])
    environment.refresh_from_db()
    cache.clear()
    return environment


def _latest_created_version(environment, *, exclude_id=None) -> AgentVersion:
    definition_id = environment.agent_version.agent_definition_id
    queryset = AgentVersion.no_workspace_objects.filter(
        agent_definition_id=definition_id
    ).order_by("-version_number")
    if exclude_id is not None:
        queryset = queryset.exclude(id=exclude_id)
    version = queryset.first()
    assert version is not None
    return version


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
        serialized = json.dumps(body)
        assert "should-not-leak" not in serialized
        lines = {line["check"]: line for line in body["readiness_lines"]}
        assert lines["start"]["status"] == ReadinessLineStatus.BLOCKED
        assert "should-not-leak" not in lines["start"]["detail"]

    @pytest.mark.parametrize("versioning_enabled", [True, False])
    def test_unmapped_preflight_failure_redacts_secrets_across_entire_run_plan(
        self, auth_client, user, workspace, storage, settings, versioning_enabled
    ):
        environment = _ten_certified(
            user, workspace, storage, f"rpb-redact-{versioning_enabled}"
        )
        _set_preflight(
            environment,
            report={
                "checks": [
                    {
                        "id": "custom_probe",
                        "label": "Custom probe https://alice:hunter2@api.example.com?api_key=rawkey123",
                        "status": "failed",
                        "missing": [
                            "PUBLIC_VAR",
                            "SECRET=should-not-leak",
                            'API_TOKEN="quoted-secret-value"',
                        ],
                    }
                ],
            },
        )
        settings.HARNESS_VERSIONING_ENABLED = versioning_enabled
        cache.clear()

        response = _run_plan(auth_client, environment.id, trials=2)

        assert response.status_code == 200, response.content
        body = response.json()
        serialized = json.dumps(body)
        for canary in (
            "should-not-leak",
            "quoted-secret-value",
            "hunter2",
            "rawkey123",
        ):
            assert canary not in serialized
        lines = {line["check"]: line for line in body["readiness_lines"]}
        assert lines["start"]["status"] == ReadinessLineStatus.BLOCKED
        assert "PUBLIC_VAR" in lines["start"]["detail"]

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
    @pytest.fixture(autouse=True)
    def _enable_live_view(self, settings):
        settings.SIMULATE_LIVE_VIEW_ENABLED = True

    def test_patch_start_command_creates_checked_version_preserving_other_settings(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        django_capture_on_commit_callbacks,
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-patch-cmd")
        )
        original_version_id = environment.agent_version_id
        original_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=original_version_id
        )
        before_payload = copy.deepcopy(environment.payload)
        before_runtime_payload = copy.deepcopy(original_runtime.agent_payload)
        before_runtime_hash = original_runtime.hash

        with django_capture_on_commit_callbacks(execute=True):
            response = _patch_env(
                auth_client,
                environment.id,
                {
                    RunPlanEditableField.START_COMMAND.value: "uvicorn app:app --port 8000"
                },
            )

        assert response.status_code == 200, response.content
        assert response.json()["overview"]["name"] == "Support Agent Env"

        original_runtime.refresh_from_db()
        assert original_runtime.agent_payload == before_runtime_payload
        assert original_runtime.hash == before_runtime_hash

        environment.refresh_from_db()
        assert environment.name == "Support Agent Env"
        assert environment.payload == before_payload
        assert environment.agent_version_id == original_version_id

        candidate = _latest_created_version(environment, exclude_id=original_version_id)
        candidate_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=candidate.id
        )
        assert candidate.status == "draft"
        assert (
            candidate_runtime.preflight_status
            == HarnessAgentVersionRuntime.PreflightStatus.PENDING
        )
        assert candidate_runtime.hash != before_runtime_hash
        assert candidate_runtime.agent_payload["requested_by_environments"] == [
            str(environment.id)
        ]
        config = candidate_runtime.agent_payload["config"]
        assert (
            config[RunPlanEditableField.START_COMMAND] == "uvicorn app:app --port 8000"
        )
        assert config[RunPlanEditableField.SESSION_ID] == "legacy_session"
        assert config["model"] == "gpt-4o"
        assert config["port"] == 8000
        assert config["target_speaks_first"] is True
        assert config["headers"] == {"X-Env": "staging"}
        assert candidate_runtime.agent_payload["connector"] == "auto"
        assert candidate_runtime.agent_payload["mode"] == "environment_backed"
        assert candidate_runtime.agent_payload["call_direction"] == "inbound"
        scheduled.assert_called_once()
        assert scheduled.call_args.kwargs["args"] == [str(candidate.id)]

    def test_patch_session_id_creates_checked_version_preserving_other_settings(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        django_capture_on_commit_callbacks,
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-patch-session")
        )
        original_version_id = environment.agent_version_id
        original_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=original_version_id
        )
        before_runtime_payload = copy.deepcopy(original_runtime.agent_payload)

        with django_capture_on_commit_callbacks(execute=True):
            response = _patch_env(
                auth_client,
                environment.id,
                {RunPlanEditableField.SESSION_ID.value: "thread_id"},
            )

        assert response.status_code == 200, response.content
        original_runtime.refresh_from_db()
        assert original_runtime.agent_payload == before_runtime_payload

        candidate = _latest_created_version(environment, exclude_id=original_version_id)
        candidate_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=candidate.id
        )
        config = candidate_runtime.agent_payload["config"]
        assert config[RunPlanEditableField.SESSION_ID] == "thread_id"
        assert config[RunPlanEditableField.START_COMMAND] == "python legacy.py"
        assert config["model"] == "gpt-4o"
        assert config["port"] == 8000
        assert config["headers"] == {"X-Env": "staging"}
        scheduled.assert_called_once()

    def test_patch_does_not_mutate_sibling_environment_pinned_to_same_version(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        django_capture_on_commit_callbacks,
    ):
        env_a, env_b = _shared(user, workspace, storage, "rpb-shared", count=2)
        for env in (env_a, env_b):
            _certify(env, storage)
            _with_rich_agent_settings(env)
            prove_pair(env, env.environment_version, env.suite_version)

        # Promote both environments onto a shared non-legacy agent version with its own runtime.
        shared_v2 = create_agent_version(
            env_a.agent_version.agent_definition,
            parent=env_a.agent_version,
            env=env_a,
            agent_payload={
                "connector": "auto",
                "mode": "environment_backed",
                "call_direction": "inbound",
                "config": _rich_agent_config(),
                "source_access": {
                    "visibility": "private",
                    "installation_id": "inst-42",
                },
            },
            source=copy.deepcopy(env_a.payload["source"]),
            trigger=HarnessAgentVersionRuntime.Trigger.AGENT_PAYLOAD,
            user=user,
            activate=False,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=shared_v2.id
        ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
        HostedHarnessJob.no_workspace_objects.filter(
            id__in=[env_a.id, env_b.id]
        ).update(agent_version=shared_v2)
        env_a.refresh_from_db()
        env_b.refresh_from_db()
        _certify(env_b, storage)

        shared_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=shared_v2.id
        )
        shared_payload_before = copy.deepcopy(shared_runtime.agent_payload)
        shared_hash_before = shared_runtime.hash
        shared_report_before = copy.deepcopy(shared_runtime.preflight_report)

        with django_capture_on_commit_callbacks(execute=True):
            response = _patch_env(
                auth_client,
                env_a.id,
                {
                    RunPlanEditableField.START_COMMAND.value: "uvicorn app:app --port 9000"
                },
            )

        assert response.status_code == 200, response.content
        shared_runtime.refresh_from_db()
        assert shared_runtime.agent_payload == shared_payload_before
        assert shared_runtime.hash == shared_hash_before
        assert shared_runtime.preflight_report == shared_report_before

        candidate = _latest_created_version(env_a, exclude_id=shared_v2.id)
        assert _preflight(candidate).status == "passed"
        settle_validations(env_a)

        env_a.refresh_from_db()
        env_b.refresh_from_db()
        assert env_a.agent_version_id == candidate.id
        assert env_b.agent_version_id == shared_v2.id

        run_a, _ = create_selected_harness_run(
            env_a,
            scenario_keys=["book-ride-airport"],
            idempotency_key="rpb-shared-run-a",
            trials=1,
        )
        run_b, _ = create_selected_harness_run(
            env_b,
            scenario_keys=["book-ride-airport"],
            idempotency_key="rpb-shared-run-b",
            trials=1,
        )
        assert (
            run_a.payload["agent"]["config"][RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 9000"
        )
        assert run_a.payload["agent"]["config"]["model"] == "gpt-4o"
        assert (
            run_b.payload["agent"]["config"][RunPlanEditableField.START_COMMAND]
            == "python legacy.py"
        )
        assert run_b.payload["agent"]["config"]["model"] == "gpt-4o"

    @pytest.mark.parametrize(
        ("report", "expected_code", "field", "fixed_value"),
        [
            (
                {
                    "error": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
                    "checks": [
                        {
                            "id": "start",
                            "status": "failed",
                            "code": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
                        }
                    ],
                },
                RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING,
                RunPlanEditableField.START_COMMAND,
                "uvicorn app:app --port 8000",
            ),
            (
                {
                    "checks": [
                        {
                            "id": "continuity",
                            "label": "Continuity",
                            "status": "failed",
                            "detail": "Turn 2 lost turn 1 session",
                        }
                    ]
                },
                RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING,
                RunPlanEditableField.SESSION_ID,
                "x_session_id",
            ),
        ],
    )
    def test_failed_plan_patch_recheck_clears_blocker_and_runner_consumes_fix(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        django_capture_on_commit_callbacks,
        report,
        expected_code,
        field,
        fixed_value,
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, f"rpb-recheck-{field.value}")
        )
        failed_version_id = environment.agent_version_id
        _set_preflight(environment, status="failed", report=report)

        blocked_plan = _run_plan(auth_client, environment.id, trials=2).json()
        assert blocked_plan["conversations"] == 0
        assert [b["code"] for b in blocked_plan["blockers"]] == [expected_code]
        assert blocked_plan["blockers"][0]["field"] == field

        # A failed recheck on a bad candidate keeps the blocker active.
        with django_capture_on_commit_callbacks(execute=True):
            bad_resp = _patch_env(
                auth_client, environment.id, {field.value: f"{fixed_value}-broken"}
            )
        assert bad_resp.status_code == 200, bad_resp.content
        bad_candidate = _latest_created_version(
            environment, exclude_id=failed_version_id
        )
        scheduled.assert_called_once()
        assert scheduled.call_args.kwargs["args"] == [str(bad_candidate.id)]
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=bad_candidate.id
        ).update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
            preflight_report=report,
        )
        cache.clear()
        still_blocked = _run_plan(auth_client, environment.id, trials=2).json()
        assert still_blocked["conversations"] == 0
        assert [b["code"] for b in still_blocked["blockers"]] == [expected_code]

        # Saving a corrected value creates a newer candidate and queues preflight.
        with django_capture_on_commit_callbacks(execute=True):
            patch_resp = _patch_env(
                auth_client, environment.id, {field.value: fixed_value}
            )
        assert patch_resp.status_code == 200, patch_resp.content
        candidate = _latest_created_version(environment, exclude_id=bad_candidate.id)
        assert scheduled.call_count == 2
        assert scheduled.call_args.kwargs["args"] == [str(candidate.id)]

        # Before preflight finishes, the blocker remains active.
        cache.clear()
        pending_plan = _run_plan(auth_client, environment.id, trials=2).json()
        assert pending_plan["conversations"] == 0
        assert [b["code"] for b in pending_plan["blockers"]] == [expected_code]

        # Once preflight and pairing validation pass, the newer version activates and supersedes the failed attempt.
        assert _preflight(candidate).status == "passed"
        settle_validations(environment)
        environment.refresh_from_db()
        assert environment.agent_version_id == candidate.id

        cache.clear()
        cleared_plan = _run_plan(auth_client, environment.id, trials=2).json()
        assert cleared_plan["blockers"] == []
        assert cleared_plan["conversations"] == 20

        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=[LOOKUP_KEYS[0]],
            idempotency_key=f"rpb-recheck-run-{field.value}",
            trials=1,
        )
        assert run.payload["agent"]["config"][field.value] == fixed_value
        assert run.payload["agent"]["config"]["model"] == "gpt-4o"
        assert run.payload["agent"]["config"]["port"] == 8000
        assert run.payload["agent"]["config"]["headers"] == {"X-Env": "staging"}

    def test_sequential_start_command_then_session_id_patch_preserves_both(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        django_capture_on_commit_callbacks,
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-patch-ladder")
        )
        original_version_id = environment.agent_version_id

        with django_capture_on_commit_callbacks(execute=True):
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
        latest = _latest_created_version(environment, exclude_id=original_version_id)
        latest_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=latest.id
        )
        config = latest_runtime.agent_payload["config"]
        assert config[RunPlanEditableField.START_COMMAND] == "python server.py"
        assert config[RunPlanEditableField.SESSION_ID] == "conversation_id"
        assert config["model"] == "gpt-4o"
        assert config["port"] == 8000

        assert _preflight(latest).status == "passed"
        settle_validations(environment)
        environment.refresh_from_db()
        assert environment.agent_version_id == latest.id

        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=[LOOKUP_KEYS[0]],
            idempotency_key="rpb-patch-ladder-run",
            trials=1,
        )
        assert (
            run.payload["agent"]["config"][RunPlanEditableField.START_COMMAND]
            == "python server.py"
        )
        assert (
            run.payload["agent"]["config"][RunPlanEditableField.SESSION_ID]
            == "conversation_id"
        )
        assert run.payload["agent"]["config"]["model"] == "gpt-4o"
        assert run.payload["agent"]["config"]["port"] == 8000

    def test_blocker_ladder_missing_command_to_continuity_failure_to_activation_preserves_both_fixes(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        django_capture_on_commit_callbacks,
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-blocker-ladder")
        )
        initial_version_id = environment.agent_version_id
        missing_command_report = {
            "error": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
            "checks": [
                {
                    "id": "start",
                    "status": "failed",
                    "code": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
                }
            ],
        }
        continuity_failure_report = {
            "checks": [
                {"id": "start", "label": "Starts", "status": "passed"},
                {
                    "id": "continuity",
                    "label": "Continuity",
                    "status": "failed",
                    "detail": "Turn 2 lost turn 1 session",
                },
            ]
        }
        _set_preflight(environment, status="failed", report=missing_command_report)

        initial_plan = _run_plan(auth_client, environment.id, trials=2).json()
        assert initial_plan["conversations"] == 0
        assert [b["code"] for b in initial_plan["blockers"]] == [
            RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING
        ]
        assert (
            initial_plan["blockers"][0]["field"] == RunPlanEditableField.START_COMMAND
        )

        # Step 1: Save start_command; creates candidate v2 and queues preflight.
        with django_capture_on_commit_callbacks(execute=True):
            cmd_patch = _patch_env(
                auth_client,
                environment.id,
                {
                    RunPlanEditableField.START_COMMAND.value: "uvicorn app:app --port 8000"
                },
            )
        assert cmd_patch.status_code == 200, cmd_patch.content
        command_candidate = _latest_created_version(
            environment, exclude_id=initial_version_id
        )
        scheduled.assert_called_once()
        assert scheduled.call_args.kwargs["args"] == [str(command_candidate.id)]

        # While v2 is pending, the active v1 blocker stays visible.
        cache.clear()
        pending_after_cmd = _run_plan(auth_client, environment.id, trials=2).json()
        assert pending_after_cmd["conversations"] == 0
        assert [b["code"] for b in pending_after_cmd["blockers"]] == [
            RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING
        ]

        # Step 2: v2 preflight passes start but fails continuity; v2 does NOT activate,
        # yet run-plan surfaces the fresh continuity blocker instead of the stale command blocker.
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=command_candidate.id
        ).update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
            preflight_report=continuity_failure_report,
        )
        environment.refresh_from_db()
        assert environment.agent_version_id == initial_version_id

        cache.clear()
        continuity_plan = _run_plan(auth_client, environment.id, trials=2).json()
        assert continuity_plan["conversations"] == 0
        assert continuity_plan["versions"]["agent"]["id"] == str(initial_version_id)
        assert [b["code"] for b in continuity_plan["blockers"]] == [
            RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING
        ]
        assert (
            continuity_plan["blockers"][0]["field"] == RunPlanEditableField.SESSION_ID
        )
        by_check = {line["check"]: line for line in continuity_plan["readiness_lines"]}
        assert by_check["continuity"]["status"] == ReadinessLineStatus.BLOCKED

        # Step 3: Save session_id; must build on failed v2 and preserve start_command + untouched settings.
        with django_capture_on_commit_callbacks(execute=True):
            session_patch = _patch_env(
                auth_client,
                environment.id,
                {RunPlanEditableField.SESSION_ID.value: "x_session_id"},
            )
        assert session_patch.status_code == 200, session_patch.content
        combined_candidate = _latest_created_version(
            environment, exclude_id=command_candidate.id
        )
        assert scheduled.call_count == 2
        assert scheduled.call_args.kwargs["args"] == [str(combined_candidate.id)]

        combined_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=combined_candidate.id
        )
        assert combined_runtime.parent.agent_version_id == command_candidate.id
        combined_config = combined_runtime.agent_payload["config"]
        assert (
            combined_config[RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 8000"
        )
        assert combined_config[RunPlanEditableField.SESSION_ID] == "x_session_id"
        assert combined_config["model"] == "gpt-4o"
        assert combined_config["port"] == 8000
        assert combined_config["headers"] == {"X-Env": "staging"}
        assert combined_config["target_speaks_first"] is True

        # While v3 is pending, continuity blocker remains active and conversations stays 0.
        cache.clear()
        pending_after_session = _run_plan(auth_client, environment.id, trials=2).json()
        assert pending_after_session["conversations"] == 0
        assert [b["code"] for b in pending_after_session["blockers"]] == [
            RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING
        ]

        # Step 4: v3 passes preflight and pairing validation -> activates and clears blockers.
        assert _preflight(combined_candidate).status == "passed"
        settle_validations(environment)
        environment.refresh_from_db()
        assert environment.agent_version_id == combined_candidate.id

        cache.clear()
        ready_plan = _run_plan(auth_client, environment.id, trials=2).json()
        assert ready_plan["blockers"] == []
        assert ready_plan["conversations"] == 20
        assert ready_plan["versions"]["agent"]["id"] == str(combined_candidate.id)

        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=[LOOKUP_KEYS[0]],
            idempotency_key="rpb-blocker-ladder-run",
            trials=1,
        )
        run_config = run.payload["agent"]["config"]
        assert (
            run_config[RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 8000"
        )
        assert run_config[RunPlanEditableField.SESSION_ID] == "x_session_id"
        assert run_config["model"] == "gpt-4o"
        assert run_config["port"] == 8000
        assert run_config["headers"] == {"X-Env": "staging"}
        assert run_config["target_speaks_first"] is True

    def test_background_activation_of_earlier_candidate_preserves_newer_failed_candidate_and_settings(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        django_capture_on_commit_callbacks,
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-bg-activate")
        )
        initial_version_id = environment.agent_version_id
        command_failure_report = {
            "error": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
            "checks": [
                {
                    "id": "start",
                    "status": "failed",
                    "code": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
                }
            ],
        }
        _set_preflight(environment, status="failed", report=command_failure_report)

        # While on v1, save start_command (v2) then session_id (v3) before v2 finishes.
        with django_capture_on_commit_callbacks(execute=True):
            cmd_resp = _patch_env(
                auth_client,
                environment.id,
                {
                    RunPlanEditableField.START_COMMAND.value: "uvicorn app:app --port 8000"
                },
            )
            session_resp = _patch_env(
                auth_client,
                environment.id,
                {RunPlanEditableField.SESSION_ID.value: "x_session_id"},
            )
        assert cmd_resp.status_code == 200, cmd_resp.content
        assert session_resp.status_code == 200, session_resp.content

        versions = list(
            AgentVersion.no_workspace_objects.filter(
                agent_definition_id=environment.agent_version.agent_definition_id
            )
            .exclude(id=initial_version_id)
            .order_by("version_number", "created_at")
        )
        assert len(versions) == 2
        v2, v3 = versions[0], versions[1]

        # Background activation completes for the earlier candidate v2 (default moves v1 -> v2).
        assert _preflight(v2).status == "passed"
        settle_validations(environment)
        environment.refresh_from_db()
        assert environment.agent_version_id == v2.id

        # The newer candidate v3 then fails preflight; its blocker MUST stay visible even though v2 is active.
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=v3.id
        ).update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
            preflight_report=command_failure_report,
        )
        cache.clear()
        plan_after_v3_fail = _run_plan(auth_client, environment.id, trials=2).json()
        assert plan_after_v3_fail["conversations"] == 0
        assert plan_after_v3_fail["versions"]["agent"]["id"] == str(v2.id)
        assert [b["code"] for b in plan_after_v3_fail["blockers"]] == [
            RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING
        ]

        # A subsequent start_command PATCH must build on failed v3 and preserve v3's session_id.
        with django_capture_on_commit_callbacks(execute=True):
            fix_resp = _patch_env(
                auth_client,
                environment.id,
                {
                    RunPlanEditableField.START_COMMAND.value: "uvicorn app:app --port 8080"
                },
            )
        assert fix_resp.status_code == 200, fix_resp.content
        v4 = _latest_created_version(environment, exclude_id=v3.id)
        v4_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=v4.id
        )
        assert v4_runtime.parent.agent_version_id == v3.id
        v4_config = v4_runtime.agent_payload["config"]
        assert (
            v4_config[RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 8080"
        )
        assert v4_config[RunPlanEditableField.SESSION_ID] == "x_session_id"
        assert v4_config["model"] == "gpt-4o"
        assert v4_config["port"] == 8000
        assert v4_config["headers"] == {"X-Env": "staging"}
        assert v4_config["target_speaks_first"] is True

        # Activating v4 supersedes failed v3, clears blockers, and delivers both settings to runs.
        assert _preflight(v4).status == "passed"
        settle_validations(environment)
        environment.refresh_from_db()
        assert environment.agent_version_id == v4.id

        cache.clear()
        ready_plan = _run_plan(auth_client, environment.id, trials=2).json()
        assert ready_plan["blockers"] == []
        assert ready_plan["conversations"] == 20
        assert ready_plan["versions"]["agent"]["id"] == str(v4.id)

        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=[LOOKUP_KEYS[0]],
            idempotency_key="rpb-bg-activate-run",
            trials=1,
        )
        assert (
            run.payload["agent"]["config"][RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 8080"
        )
        assert (
            run.payload["agent"]["config"][RunPlanEditableField.SESSION_ID]
            == "x_session_id"
        )

    def test_shared_agent_deduplicated_pending_candidate_failure_visible_to_second_env_and_preserves_command(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        django_capture_on_commit_callbacks,
    ):
        env_a, env_b = _shared(user, workspace, storage, "rpb-shared-dedup", count=2)
        for env in (env_a, env_b):
            _certify(env, storage)
            _with_rich_agent_settings(env)
            prove_pair(env, env.environment_version, env.suite_version)

        shared_v2 = create_agent_version(
            env_a.agent_version.agent_definition,
            parent=env_a.agent_version,
            env=env_a,
            agent_payload={
                "connector": "auto",
                "mode": "environment_backed",
                "call_direction": "inbound",
                "config": _rich_agent_config(),
                "source_access": {
                    "visibility": "private",
                    "installation_id": "inst-42",
                },
            },
            source=copy.deepcopy(env_a.payload["source"]),
            trigger=HarnessAgentVersionRuntime.Trigger.AGENT_PAYLOAD,
            user=user,
            activate=False,
        )
        missing_cmd_report = {
            "error": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
            "checks": [
                {
                    "id": "start",
                    "status": "failed",
                    "code": RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value,
                }
            ],
        }
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=shared_v2.id
        ).update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
            preflight_report=missing_cmd_report,
        )
        HostedHarnessJob.no_workspace_objects.filter(
            id__in=[env_a.id, env_b.id]
        ).update(agent_version=shared_v2)
        env_a.refresh_from_db()
        env_b.refresh_from_db()

        # Env A and Env B both PATCH the same start_command while the check is pending:
        # create_agent_version deduplicates Env B onto Env A's candidate (created_for_environment stays env_a).
        with django_capture_on_commit_callbacks(execute=True):
            resp_a = _patch_env(
                auth_client,
                env_a.id,
                {
                    RunPlanEditableField.START_COMMAND.value: "uvicorn app:app --port 8000"
                },
            )
            resp_b = _patch_env(
                auth_client,
                env_b.id,
                {
                    RunPlanEditableField.START_COMMAND.value: "uvicorn app:app --port 8000"
                },
            )
        assert resp_a.status_code == 200, resp_a.content
        assert resp_b.status_code == 200, resp_b.content

        shared_candidate = _latest_created_version(env_a, exclude_id=shared_v2.id)
        shared_candidate_rt = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=shared_candidate.id
        )
        assert shared_candidate_rt.agent_payload["created_for_environment"] == str(
            env_a.id
        )
        assert set(shared_candidate_rt.agent_payload["requested_by_environments"]) == {
            str(env_a.id),
            str(env_b.id),
        }

        # Shared candidate fails continuity: Env B must see the continuity blocker without activating it.
        continuity_report = {
            "checks": [
                {"id": "start", "label": "Starts", "status": "passed"},
                {
                    "id": "continuity",
                    "label": "Continuity",
                    "status": "failed",
                    "detail": "Turn 2 lost turn 1 session",
                },
            ]
        }
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=shared_candidate.id
        ).update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
            preflight_report=continuity_report,
        )
        env_b.refresh_from_db()
        assert env_b.agent_version_id == shared_v2.id

        cache.clear()
        plan_b = _run_plan(auth_client, env_b.id, trials=2).json()
        assert plan_b["conversations"] == 0
        assert plan_b["versions"]["agent"]["id"] == str(shared_v2.id)
        assert [b["code"] for b in plan_b["blockers"]] == [
            RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING
        ]
        assert plan_b["blockers"][0]["field"] == RunPlanEditableField.SESSION_ID

        # Env B's subsequent session_id PATCH must build on the shared candidate and preserve start_command.
        with django_capture_on_commit_callbacks(execute=True):
            session_resp = _patch_env(
                auth_client,
                env_b.id,
                {RunPlanEditableField.SESSION_ID.value: "x_session_id"},
            )
        assert session_resp.status_code == 200, session_resp.content
        env_b_candidate = _latest_created_version(env_b, exclude_id=shared_candidate.id)
        env_b_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=env_b_candidate.id
        )
        assert env_b_runtime.parent.agent_version_id == shared_candidate.id
        b_config = env_b_runtime.agent_payload["config"]
        assert (
            b_config[RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 8000"
        )
        assert b_config[RunPlanEditableField.SESSION_ID] == "x_session_id"
        assert b_config["model"] == "gpt-4o"
        assert b_config["port"] == 8000
        assert b_config["headers"] == {"X-Env": "staging"}
        assert b_config["target_speaks_first"] is True

        # Passing preflight + validation activates Env B only, delivering both settings while Env A stays isolated.
        assert _preflight(env_b_candidate).status == "passed"
        settle_validations(env_b)
        env_a.refresh_from_db()
        env_b.refresh_from_db()
        assert env_b.agent_version_id == env_b_candidate.id
        assert env_a.agent_version_id == shared_v2.id

        cache.clear()
        ready_plan_b = _run_plan(auth_client, env_b.id, trials=2).json()
        assert ready_plan_b["blockers"] == []
        assert ready_plan_b["conversations"] > 0

        plan_a = _run_plan(auth_client, env_a.id, trials=2).json()
        assert plan_a["conversations"] == 0
        assert [b["code"] for b in plan_a["blockers"]] == [
            RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING
        ]

        run_b, _ = create_selected_harness_run(
            env_b,
            scenario_keys=["book-ride-airport"],
            idempotency_key="rpb-shared-dedup-run-b",
            trials=1,
        )
        assert (
            run_b.payload["agent"]["config"][RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 8000"
        )
        assert (
            run_b.payload["agent"]["config"][RunPlanEditableField.SESSION_ID]
            == "x_session_id"
        )

    def test_manual_default_move_turns_down_earlier_failed_candidate(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        django_capture_on_commit_callbacks,
    ):
        from simulate.services.harness_agent_versions import make_default

        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-manual-move")
        )
        _set_preflight(
            environment,
            status=HarnessAgentVersionRuntime.PreflightStatus.PASSED.value,
            report={"checks": [{"id": "start", "status": "passed"}]},
        )
        v1 = environment.agent_version

        # Create and activate a healthy v2, then submit a broken PATCH v3 that fails.
        with django_capture_on_commit_callbacks(execute=True):
            v2_resp = _patch_env(
                auth_client,
                environment.id,
                {
                    RunPlanEditableField.START_COMMAND.value: "uvicorn app:app --port 8001"
                },
            )
        assert v2_resp.status_code == 200, v2_resp.content
        v2 = _latest_created_version(environment, exclude_id=v1.id)
        assert _preflight(v2).status == "passed"
        settle_validations(environment)
        environment.refresh_from_db()
        assert environment.agent_version_id == v2.id

        with django_capture_on_commit_callbacks(execute=True):
            v3_resp = _patch_env(
                auth_client,
                environment.id,
                {RunPlanEditableField.SESSION_ID.value: "broken_session"},
            )
        assert v3_resp.status_code == 200, v3_resp.content
        v3 = _latest_created_version(environment, exclude_id=v2.id)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=v3.id
        ).update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
            preflight_report={
                "checks": [
                    {"id": "start", "status": "passed"},
                    {
                        "id": "continuity",
                        "status": "failed",
                        "detail": "Turn 2 lost turn 1 session",
                    },
                ]
            },
        )
        cache.clear()
        blocked = _run_plan(auth_client, environment.id, trials=2).json()
        assert blocked["conversations"] == 0
        assert [b["code"] for b in blocked["blockers"]] == [
            RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING
        ]

        # Manually moving the default back to v1 turns down failed v3.
        assert make_default(v1, environment, user=user) in ("activated", "validating")
        settle_validations(environment)
        environment.refresh_from_db()
        assert environment.agent_version_id == v1.id

        cache.clear()
        restored = _run_plan(auth_client, environment.id, trials=2).json()
        assert restored["blockers"] == []
        assert restored["conversations"] == 20

        # A subsequent PATCH after manual move builds on v1 rather than turned-down v3.
        with django_capture_on_commit_callbacks(execute=True):
            after_move = _patch_env(
                auth_client,
                environment.id,
                {
                    RunPlanEditableField.START_COMMAND.value: "uvicorn app:app --port 8002"
                },
            )
        assert after_move.status_code == 200, after_move.content
        v4 = _latest_created_version(environment, exclude_id=v3.id)
        v4_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=v4.id
        )
        assert v4_runtime.parent.agent_version_id == v1.id
        assert (
            v4_runtime.agent_payload["config"][RunPlanEditableField.SESSION_ID]
            == "legacy_session"
        )

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_patches_serialize_and_preserve_both_fields(
        self,
        auth_client,
        user,
        workspace,
        storage,
        scheduled,
        monkeypatch,
    ):
        from simulate.services import harness_agent_settings, harness_agent_versions
        from tfc.middleware.workspace_context import clear_workspace_context

        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-concurrent-patch")
        )
        initial_version_id = environment.agent_version_id

        real_lock = harness_agent_versions.advisory_xact_lock
        real_create = harness_agent_settings._create_config_agent_version
        expected_lock_name = f"harness-env-settings:{environment.id}"

        first_locked = threading.Event()
        second_entering_lock = threading.Event()
        order_guard = threading.Lock()
        events: list[str] = []
        lock_calls = 0

        def synchronized_lock(name: str) -> None:
            nonlocal lock_calls
            if name != expected_lock_name:
                real_lock(name)
                return
            with order_guard:
                lock_calls += 1
                call_index = lock_calls
            if call_index == 1:
                real_lock(name)
                with order_guard:
                    events.append("t1_locked")
                first_locked.set()
                assert second_entering_lock.wait(timeout=10), (
                    "second concurrent PATCH never reached advisory lock"
                )
                return
            with order_guard:
                events.append("t2_entering_lock")
            second_entering_lock.set()
            real_lock(name)
            with order_guard:
                events.append("t2_locked")

        def tracked_create(*args, **kwargs):
            result = real_create(*args, **kwargs)
            config_updates = args[2]
            if RunPlanEditableField.START_COMMAND.value in config_updates:
                with order_guard:
                    events.append("t1_created")
            return result

        monkeypatch.setattr(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(
            harness_agent_versions, "advisory_xact_lock", synchronized_lock
        )
        monkeypatch.setattr(
            harness_agent_settings, "_create_config_agent_version", tracked_create
        )

        responses: dict[str, object] = {}
        errors: list[BaseException] = []

        def run_patch(label: str, body: dict[str, str]) -> None:
            try:
                client = APIClient()
                client.force_authenticate(user=user)
                client.credentials(
                    HTTP_X_WORKSPACE_ID=str(workspace.id),
                    HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
                )
                responses[label] = _patch_env(client, environment.id, body)
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                clear_workspace_context()
                connections.close_all()

        thread_one = threading.Thread(
            target=run_patch,
            args=(
                "command",
                {
                    RunPlanEditableField.START_COMMAND.value: (
                        "uvicorn app:app --port 8000"
                    )
                },
            ),
        )
        thread_two = threading.Thread(
            target=run_patch,
            args=(
                "session",
                {RunPlanEditableField.SESSION_ID.value: "x_session_id"},
            ),
        )

        thread_one.start()
        assert first_locked.wait(timeout=10), (
            "first concurrent PATCH never acquired advisory lock"
        )
        thread_two.start()
        thread_one.join(timeout=15)
        thread_two.join(timeout=15)
        assert not thread_one.is_alive()
        assert not thread_two.is_alive()
        assert not errors, errors

        assert responses["command"].status_code == 200, responses["command"].content
        assert responses["session"].status_code == 200, responses["session"].content
        assert events.index("t1_locked") < events.index("t2_entering_lock")
        assert events.index("t2_entering_lock") < events.index("t1_created")
        assert events.index("t1_created") < events.index("t2_locked")
        assert scheduled.call_count == 2

        latest = _latest_created_version(environment, exclude_id=initial_version_id)
        latest_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=latest.id
        )
        candidate_config = latest_runtime.agent_payload["config"]
        assert (
            candidate_config[RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 8000"
        )
        assert candidate_config[RunPlanEditableField.SESSION_ID] == "x_session_id"
        assert candidate_config["model"] == "gpt-4o"
        assert candidate_config["port"] == 8000
        assert candidate_config["headers"] == {"X-Env": "staging"}
        assert candidate_config["target_speaks_first"] is True

        assert _preflight(latest).status == "passed"
        settle_validations(environment)
        environment.refresh_from_db()
        assert environment.agent_version_id == latest.id

        activated_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=environment.agent_version_id
        )
        activated_config = activated_runtime.agent_payload["config"]
        assert (
            activated_config[RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 8000"
        )
        assert activated_config[RunPlanEditableField.SESSION_ID] == "x_session_id"
        assert activated_config["model"] == "gpt-4o"
        assert activated_config["port"] == 8000
        assert activated_config["headers"] == {"X-Env": "staging"}
        assert activated_config["target_speaks_first"] is True

        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=[LOOKUP_KEYS[0]],
            idempotency_key="rpb-concurrent-patch-run",
            trials=1,
        )
        run_config = run.payload["agent"]["config"]
        assert (
            run_config[RunPlanEditableField.START_COMMAND]
            == "uvicorn app:app --port 8000"
        )
        assert run_config[RunPlanEditableField.SESSION_ID] == "x_session_id"
        assert run_config["model"] == "gpt-4o"
        assert run_config["port"] == 8000
        assert run_config["headers"] == {"X-Env": "staging"}
        assert run_config["target_speaks_first"] is True

    def test_unversioned_patch_updates_only_requested_field(
        self, auth_client, user, workspace, storage, settings
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-patch-unver")
        )
        before_payload = copy.deepcopy(environment.payload)
        settings.HARNESS_VERSIONING_ENABLED = False

        response = _patch_env(
            auth_client,
            environment.id,
            {RunPlanEditableField.START_COMMAND.value: "python unversioned.py"},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert (
            body["settings"]["agent"]["config"][RunPlanEditableField.START_COMMAND]
            == "python unversioned.py"
        )
        assert (
            body["settings"]["agent"]["config"][RunPlanEditableField.SESSION_ID]
            == "legacy_session"
        )
        assert body["settings"]["agent"]["config"]["model"] == "gpt-4o"
        environment.refresh_from_db()
        expected = copy.deepcopy(before_payload)
        expected["agent"]["config"][RunPlanEditableField.START_COMMAND] = (
            "python unversioned.py"
        )
        assert environment.payload == expected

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

    def test_patch_agent_fields_rejected_with_404_when_live_view_disabled(
        self,
        auth_client,
        user,
        workspace,
        storage,
        settings,
    ):
        environment = _with_rich_agent_settings(
            _ten_certified(user, workspace, storage, "rpb-patch-flag-off")
        )
        version_count_before = AgentVersion.no_workspace_objects.filter(
            organization=user.organization
        ).count()
        settings.SIMULATE_LIVE_VIEW_ENABLED = False
        settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()

        for field_name, field_value in (
            (RunPlanEditableField.START_COMMAND.value, "uvicorn app:app --port 8000"),
            (RunPlanEditableField.SESSION_ID.value, "conversation_id"),
        ):
            blocked = _patch_env(auth_client, environment.id, {field_name: field_value})
            assert blocked.status_code == 404, blocked.content
            assert blocked.json()["code"] == "live_view_disabled"

        assert (
            AgentVersion.no_workspace_objects.filter(
                organization=user.organization
            ).count()
            == version_count_before
        )

        # Plain rename remains available when live view is off.
        renamed = _patch_env(auth_client, environment.id, {"name": "Renamed Env"})
        assert renamed.status_code == 200, renamed.content
        assert renamed.json()["overview"]["name"] == "Renamed Env"

        # Enabling live view via org allowlist re-enables inline blocker PATCH.
        settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset({str(user.organization_id)})
        allowed = _patch_env(
            auth_client,
            environment.id,
            {RunPlanEditableField.SESSION_ID.value: "conversation_id"},
        )
        assert allowed.status_code == 200, allowed.content
