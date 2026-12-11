"""Resume plan selector and endpoint tests (LV-B9 / T21)."""

from __future__ import annotations

import uuid

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.models import (
    AgentDefinition,
    AgentFixRun,
    AgentVersion,
    CallExecution,
    HarnessEnvironmentVersion,
    HarnessSuiteVersion,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    HostedHarnessStageOutput,
    RunTest,
    TestExecution,
)
from simulate.models.harness_versioning import VersionOrigin, VersionStatus
from simulate.serializers.live_view import RunResumePlanResponseSerializer
from simulate.services.hosted_harness import (
    RERUN_EXECUTION_KEYS,
    create_hosted_job,
    create_selected_harness_run,
    project_terminal_job_onto_run,
    provision_scenarios,
    register_attempt,
)
from simulate.services.scoring_status import settle_run
from simulate.tests.test_harness_provider import _v1_payload
from simulate.tests.test_rerun_calls_in_run import (  # noqa: F401
    BASE_URL,
    _finish,
    _persona,
    calls,
    finished_run,
    workflow,
)
from simulate.tests.test_run_resume import (  # noqa: F401
    CALL,
    _failure,
    _result,
    _resume,
    interrupted_run,
)

pytestmark = pytest.mark.django_db

RESUME_PLAN_URL = "/simulate/v3/test-executions/{}/resume-plan/"

EXTERNAL_TOOLS_CONTRACT = {
    "tool_entrypoints": [
        {
            "tool": "issue_refund",
            "mode": "service",
            "service": "tools-api",
            "endpoint": "refunds/issue",
            "method": "POST",
            "effect": "write",
        },
        {
            "tool": "send_refund_email",
            "mode": "import",
            "module": "agent.email",
            "callable": "send_refund_email",
            "effect": "write",
        },
        {
            "tool": "charge_card",
            "mode": "import",
            "module": "agent.billing",
            "callable": "charge_card",
            "effect": "write",
        },
    ],
    "dependencies": [
        {"name": "tools-api", "used_by": ["issue_refund"]},
        {
            "name": "orders-db",
            "engine": "postgres",
            "reached": {"dsn_env": "DATABASE_URL"},
            "used_by": ["get_order"],
        },
        {
            "name": "local-ledger",
            "engine": "http",
            "reached": {"host": "127.0.0.1", "port": 8090},
            "used_by": ["get_ledger"],
        },
        {
            "name": "email-provider",
            "engine": "http",
            "reached": {"dsn_env": "EMAIL_API_URL"},
            "used_by": ["send_refund_email"],
        },
        {
            "name": "payments-api",
            "reached": {"url": "https://pay.example.com"},
            "used_by": ["charge_card"],
        },
    ],
}

SEALED_TOOLS_CONTRACT = {
    "tool_entrypoints": [
        {
            "tool": "send_refund_email",
            "mode": "service",
            "service": "tools-api",
            "endpoint": "email/refund",
            "method": "POST",
            "effect": "write",
        },
    ],
    "dependencies": [
        {
            "name": "email-provider",
            "engine": "http",
            "reached": {"dsn_env": "EMAIL_API_URL"},
            "used_by": ["send_refund_email"],
        },
    ],
}


@pytest.fixture(autouse=True)
def enable_live_view(settings):
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()


def _get_resume_plan(client, test_execution_id):
    return client.get(RESUME_PLAN_URL.format(test_execution_id))


def _create_multi_trial_interrupted_run(
    user,
    workspace,
    settings,
    *,
    scenario_specs: list[tuple[str, int | None, str]],
    trials: int = 2,
    idempotency_suffix: str = "multi",
) -> tuple[HostedHarnessJob, HostedHarnessJob]:
    """Create an environment + interrupted multi-trial run with authored scenario metadata."""
    settings.HARNESS_PUBLIC_BASE_URL = BASE_URL
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=len(scenario_specs)),
        idempotency_key=f"env-{idempotency_suffix}",
        workspace=workspace,
    )
    authoring = register_attempt(environment.id, endpoint_base_url=BASE_URL).attempt
    provision_scenarios(
        authoring,
        {
            "operation": "provision",
            "name": "Resume plan suite",
            "modality": "text",
            "personas": [_persona(key) for key, _, _ in scenario_specs],
        },
    )
    for key, number, name in scenario_specs:
        HostedHarnessScenario.no_workspace_objects.filter(
            job=environment, scenario_key=key
        ).update(number=number, name=name)

    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "authoring_object_key": "harness/environments/authored.tar.gz",
    }
    environment.payload = payload
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=[key for key, _, _ in scenario_specs],
        trials=trials,
        idempotency_key=f"run-{idempotency_suffix}",
    )
    attempt = register_attempt(run.id, endpoint_base_url=BASE_URL).attempt
    for call in CallExecution.no_workspace_objects.filter(
        test_execution_id=run.test_execution_id
    ):
        call.status = CallExecution.CallStatus.COMPLETED
        call.completed_at = timezone.now()
        call.call_metadata = {**(call.call_metadata or {}), "eval_completed": True}
        call.save(update_fields=["status", "completed_at", "call_metadata"])
    _finish(attempt, "failed", "sandbox-1")
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.FAILED, current_stage="failed"
    )
    TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.FAILED
    )
    run.refresh_from_db()
    return environment, run


def test_resume_plan_matches_rerun_calls_unfinished_only_one_to_one(
    auth_client,
    user,
    workspace,
    settings,
    workflow,  # noqa: F811
):
    _, run = _create_multi_trial_interrupted_run(
        user,
        workspace,
        settings,
        scenario_specs=[
            ("cancel-subscription", 1, "Cancel annual subscription"),
            ("address-change", 2, "Update shipping address"),
            ("refund-status", 3, "Check refund status"),
        ],
        trials=2,
        idempotency_suffix="t21-parity",
    )
    executions = {
        (execution.source_scenario.scenario_key, execution.trial_index): execution
        for execution in HostedHarnessExecution.no_workspace_objects.filter(
            job=run
        ).select_related("source_scenario", "call_execution")
    }

    # Three finished (billable) trials: passed, agent failure with call, simulator failure with call.
    _result(run, executions[("cancel-subscription", 1)].call_execution, status="passed")
    _result(
        run,
        executions[("address-change", 1)].call_execution,
        status="errored",
        body={"failure": _failure("agent", "target_agent_failed")},
    )
    _result(
        run,
        executions[("refund-status", 1)].call_execution,
        status="errored",
        body={"failure": _failure("simulator", "evidence_missing")},
    )

    # Three unfinished (non-billable) trials: platform failure, skipped receipt, no receipt.
    _result(
        run,
        executions[("cancel-subscription", 2)].call_execution,
        status="errored",
        body={"failure": _failure("infrastructure", "sandbox_lost")},
    )
    _result(
        run,
        executions[("address-change", 2)].call_execution,
        status="skipped",
        body={"call": None},
    )
    # ("refund-status", 2) intentionally has no receipt (not_started).

    plan_response = _get_resume_plan(auth_client, run.test_execution_id)

    assert plan_response.status_code == status.HTTP_200_OK, plan_response.content
    plan_body = plan_response.json()
    serializer = RunResumePlanResponseSerializer(data=plan_body)
    assert serializer.is_valid(), serializer.errors

    expected_unfinished = [
        {
            "scenario_key": executions[("cancel-subscription", 2)].execution_key,
            "scenario_name": "Cancel annual subscription",
            "trial_index": 2,
        },
        {
            "scenario_key": executions[("address-change", 2)].execution_key,
            "scenario_name": "Update shipping address",
            "trial_index": 2,
        },
        {
            "scenario_key": executions[("refund-status", 2)].execution_key,
            "scenario_name": "Check refund status",
            "trial_index": 2,
        },
    ]
    assert plan_body == {
        "unfinished": expected_unfinished,
        "finished_count": 3,
        "external_action_tools": [],
    }

    # Reading the resume plan must not mutate job or call state.
    run.refresh_from_db()
    assert run.state == HostedHarnessJob.State.FAILED

    # Invoking rerun-calls with unfinished_only=true must select the exact same trials 1-to-1.
    _, start_workflow = workflow
    resume_response = _resume(auth_client, run)

    assert resume_response.status_code == status.HTTP_202_ACCEPTED, (
        resume_response.content
    )
    expected_unfinished_call_ids = {
        str(executions[("cancel-subscription", 2)].call_execution_id),
        str(executions[("address-change", 2)].call_execution_id),
        str(executions[("refund-status", 2)].call_execution_id),
    }
    assert (
        set(resume_response.json()["successful_reruns"]) == expected_unfinished_call_ids
    )

    run.refresh_from_db()
    assert run.payload["metadata"][RERUN_EXECUTION_KEYS] == sorted(
        item["scenario_key"] for item in plan_body["unfinished"]
    )
    start_workflow.assert_called_once()

    # Finished trials remain COMPLETED with receipts intact; unfinished trials reset to PENDING.
    for finished_pair in (
        ("cancel-subscription", 1),
        ("address-change", 1),
        ("refund-status", 1),
    ):
        call_status = CallExecution.no_workspace_objects.values_list(
            "status", flat=True
        ).get(id=executions[finished_pair].call_execution_id)
        assert call_status == CallExecution.CallStatus.COMPLETED
        assert HostedHarnessReceipt.no_workspace_objects.filter(
            job=run, execution=executions[finished_pair]
        ).exists()
    for unfinished_pair in (
        ("cancel-subscription", 2),
        ("address-change", 2),
        ("refund-status", 2),
    ):
        call_status = CallExecution.no_workspace_objects.values_list(
            "status", flat=True
        ).get(id=executions[unfinished_pair].call_execution_id)
        assert call_status == CallExecution.CallStatus.PENDING


@pytest.mark.parametrize(
    ("receipt_status", "receipt_body", "expected_unfinished", "expected_finished"),
    [
        (
            "errored",
            {"call": None, "failure": _failure("platform_sync", "usage_exhausted")},
            2,
            0,
        ),
        (
            "errored",
            {"failure": _failure("infrastructure", "call_failed")},
            2,
            0,
        ),
        (
            "errored",
            {"failure": _failure("connectivity", "provider_rate_limited")},
            2,
            0,
        ),
        (
            "errored",
            {"call": None, "failure": _failure("environment", "world_unavailable")},
            2,
            0,
        ),
        (
            "errored",
            {"call": None, "failure": _failure("simulator", "setup_crashed")},
            2,
            0,
        ),
        (
            "skipped",
            {"call": None},
            2,
            0,
        ),
        (
            "errored",
            {"failure": _failure("grading", "grader_failed")},
            1,
            1,
        ),
        (
            "errored",
            {"failure": _failure("simulator", "evidence_missing")},
            1,
            1,
        ),
        (
            "errored",
            {"failure": _failure("agent", "target_agent_failed")},
            1,
            1,
        ),
        (
            "failed",
            {},
            1,
            1,
        ),
        (
            "passed",
            {},
            1,
            1,
        ),
    ],
    ids=[
        "usage-limit",
        "infrastructure-failure",
        "connectivity-failure",
        "never-started-environment",
        "never-started-simulator",
        "skipped",
        "grading-failure-completed-unscorable",
        "simulator-failure-charged",
        "agent-failure-charged",
        "failed-verdict",
        "passed",
    ],
)
def test_resume_plan_classification_matches_rerun_calls_matrix(
    auth_client,
    finished_run,  # noqa: F811
    calls,  # noqa: F811
    workflow,  # noqa: F811
    receipt_status,
    receipt_body,
    expected_unfinished,
    expected_finished,
):
    first_call, _ = calls
    _result(finished_run, first_call, status=receipt_status, body=receipt_body)
    HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
        state=HostedHarnessJob.State.CANCELED
    )
    TestExecution.no_workspace_objects.filter(id=finished_run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.CANCELLED
    )

    plan_response = _get_resume_plan(auth_client, finished_run.test_execution_id)
    assert plan_response.status_code == status.HTTP_200_OK, plan_response.content
    plan_body = plan_response.json()
    assert len(plan_body["unfinished"]) == expected_unfinished
    assert plan_body["finished_count"] == expected_finished

    resume_response = _resume(auth_client, finished_run)
    assert resume_response.status_code == status.HTTP_202_ACCEPTED, (
        resume_response.content
    )
    assert resume_response.json()["success_count"] == expected_unfinished


def test_resume_plan_deterministic_ordering_and_scenario_name_fallbacks(
    auth_client,
    user,
    workspace,
    settings,
):
    environment, run = _create_multi_trial_interrupted_run(
        user,
        workspace,
        settings,
        scenario_specs=[
            ("zeta-unnumbered", None, ""),
            ("beta-second", 2, "Second authored scenario"),
            ("alpha-unnumbered", None, "   "),
            ("gamma-first", 1, "First authored scenario"),
        ],
        trials=2,
        idempotency_suffix="ordering",
    )
    suite_version = HarnessSuiteVersion.no_workspace_objects.create(
        job=environment,
        organization=user.organization,
        version_number=1,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.AUTHORING,
        hash="sha256:" + "1" * 64,
        archive_object_key="harness/suites/ordering.tar.gz",
        archive_sha256="1" * 64,
        archive_size=128,
        documents={
            "scenarios": [
                {
                    "scenario_key": "beta-second",
                    "name": "Pinned suite title for beta",
                }
            ]
        },
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        suite_version=suite_version
    )

    response = _get_resume_plan(auth_client, run.test_execution_id)

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["finished_count"] == 0
    assert [
        (entry["scenario_name"], entry["trial_index"]) for entry in body["unfinished"]
    ] == [
        ("First authored scenario", 1),
        ("First authored scenario", 2),
        ("Pinned suite title for beta", 1),
        ("Pinned suite title for beta", 2),
        ("alpha-unnumbered", 1),
        ("alpha-unnumbered", 2),
        ("zeta-unnumbered", 1),
        ("zeta-unnumbered", 2),
    ]


@pytest.mark.parametrize("storage_mode", ["stage_outputs_json", "normalized_row"])
def test_resume_plan_external_action_tools_from_environment_contract(
    auth_client,
    interrupted_run,  # noqa: F811
    storage_mode,
):
    environment = HostedHarnessJob.no_workspace_objects.get(
        id=interrupted_run.environment_id
    )
    if storage_mode == "stage_outputs_json":
        environment.stage_outputs = [
            {"kind": "contract", "data": EXTERNAL_TOOLS_CONTRACT}
        ]
        environment.save(update_fields=["stage_outputs", "updated_at"])
    else:
        HostedHarnessStageOutput.no_workspace_objects.create(
            job=environment,
            kind="contract",
            data=EXTERNAL_TOOLS_CONTRACT,
        )

    response = _get_resume_plan(auth_client, interrupted_run.test_execution_id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["external_action_tools"] == [
        "charge_card",
        "send_refund_email",
    ]


@pytest.mark.parametrize(
    ("live_contract", "verified_contract", "expected_tools"),
    [
        (
            SEALED_TOOLS_CONTRACT,
            EXTERNAL_TOOLS_CONTRACT,
            ["charge_card", "send_refund_email"],
        ),
        (
            EXTERNAL_TOOLS_CONTRACT,
            SEALED_TOOLS_CONTRACT,
            [],
        ),
    ],
    ids=["verified-adds-external-tools", "verified-seals-external-tools"],
)
def test_resume_plan_verified_stage_output_overrides_conflicting_live_stage_outputs(
    auth_client,
    interrupted_run,  # noqa: F811
    live_contract,
    verified_contract,
    expected_tools,
):
    HostedHarnessJob.no_workspace_objects.filter(id=interrupted_run.id).update(
        capability_snapshot=None
    )
    environment = HostedHarnessJob.no_workspace_objects.get(
        id=interrupted_run.environment_id
    )
    environment.stage_outputs = [{"kind": "contract", "data": live_contract}]
    environment.save(update_fields=["stage_outputs", "updated_at"])
    HostedHarnessStageOutput.no_workspace_objects.create(
        job=environment,
        kind="contract",
        data=verified_contract,
    )

    response = _get_resume_plan(auth_client, interrupted_run.test_execution_id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["external_action_tools"] == expected_tools


def test_resume_plan_pinned_version_takes_precedence_over_verified_stage_output(
    auth_client,
    organization,
    interrupted_run,  # noqa: F811
):
    HostedHarnessJob.no_workspace_objects.filter(id=interrupted_run.id).update(
        capability_snapshot=None
    )
    environment = HostedHarnessJob.no_workspace_objects.get(
        id=interrupted_run.environment_id
    )
    HostedHarnessStageOutput.no_workspace_objects.create(
        job=environment,
        kind="contract",
        data=EXTERNAL_TOOLS_CONTRACT,
    )
    pinned_sealed = HarnessEnvironmentVersion.no_workspace_objects.create(
        job=environment,
        organization=organization,
        version_number=1,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.AUTHORING,
        hash="sha256:" + "4" * 64,
        archive_object_key="harness/env/pinned-sealed.tar.gz",
        archive_sha256="4" * 64,
        archive_size=128,
        documents={"contract": SEALED_TOOLS_CONTRACT},
    )
    HostedHarnessJob.no_workspace_objects.filter(id=interrupted_run.id).update(
        environment_version=pinned_sealed
    )

    response = _get_resume_plan(auth_client, interrupted_run.test_execution_id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["external_action_tools"] == []


def test_resume_plan_external_action_tools_uses_pinned_environment_version(
    auth_client,
    organization,
    interrupted_run,  # noqa: F811
):
    environment = HostedHarnessJob.no_workspace_objects.get(
        id=interrupted_run.environment_id
    )
    v1_external = HarnessEnvironmentVersion.no_workspace_objects.create(
        job=environment,
        organization=organization,
        version_number=1,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.AUTHORING,
        hash="sha256:" + "2" * 64,
        archive_object_key="harness/env/v1.tar.gz",
        archive_sha256="2" * 64,
        archive_size=128,
        documents={"contract": EXTERNAL_TOOLS_CONTRACT},
    )
    v2_sealed = HarnessEnvironmentVersion.no_workspace_objects.create(
        job=environment,
        organization=organization,
        version_number=2,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.AUTHORING,
        hash="sha256:" + "3" * 64,
        archive_object_key="harness/env/v2.tar.gz",
        archive_sha256="3" * 64,
        archive_size=128,
        parent=v1_external,
        documents={"contract": SEALED_TOOLS_CONTRACT},
    )
    # Default environment points to v2 (sealed), while the interrupted run is pinned to v1.
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        environment_version=v2_sealed
    )
    HostedHarnessJob.no_workspace_objects.filter(id=interrupted_run.id).update(
        environment_version=v1_external
    )

    pinned_v1_response = _get_resume_plan(
        auth_client, interrupted_run.test_execution_id
    )
    assert pinned_v1_response.status_code == status.HTTP_200_OK
    assert pinned_v1_response.json()["external_action_tools"] == [
        "charge_card",
        "send_refund_email",
    ]

    # When the run itself is pinned to the sealed v2 version, no external tools are flagged.
    HostedHarnessJob.no_workspace_objects.filter(id=interrupted_run.id).update(
        environment_version=v2_sealed
    )
    pinned_v2_response = _get_resume_plan(
        auth_client, interrupted_run.test_execution_id
    )
    assert pinned_v2_response.status_code == status.HTTP_200_OK
    assert pinned_v2_response.json()["external_action_tools"] == []


def test_resume_plan_external_action_tools_from_capability_snapshot_and_empty_default(
    auth_client,
    interrupted_run,  # noqa: F811
):
    empty_response = _get_resume_plan(auth_client, interrupted_run.test_execution_id)
    assert empty_response.status_code == status.HTTP_200_OK
    assert empty_response.json()["external_action_tools"] == []

    HostedHarnessJob.no_workspace_objects.filter(id=interrupted_run.id).update(
        capability_snapshot={
            "rows": [
                {
                    "id": "tool_routing",
                    "reason_code": "production_only",
                    "targets": [
                        {
                            "kind": "tool",
                            "name": "send_refund_email",
                            "result": "failed",
                        },
                        {"kind": "tool", "name": "charge_card", "result": "failed"},
                        {
                            "kind": "tool",
                            "name": "send_refund_email",
                            "result": "failed",
                        },
                        {"kind": "check", "name": "ignored_check", "result": "failed"},
                    ],
                },
                {
                    "id": "reset",
                    "reason_code": "reset_failed",
                    "targets": [
                        {"kind": "tool", "name": "not_external", "result": "failed"}
                    ],
                },
            ]
        }
    )

    snapshot_response = _get_resume_plan(auth_client, interrupted_run.test_execution_id)
    assert snapshot_response.status_code == status.HTTP_200_OK
    assert snapshot_response.json()["external_action_tools"] == [
        "charge_card",
        "send_refund_email",
    ]


def test_resume_plan_refuses_completed_all_finished_in_progress_non_harness_and_missing_pin(
    auth_client,
    organization,
    workspace,
    finished_run,  # noqa: F811
    calls,  # noqa: F811
):
    # 1. Completed run -> 409 run_not_interrupted.
    completed_response = _get_resume_plan(auth_client, finished_run.test_execution_id)
    assert completed_response.status_code == status.HTTP_409_CONFLICT
    assert completed_response.json()["code"] == "run_not_interrupted"

    # 2. Active/evaluating run -> 409 rerun_in_progress.
    TestExecution.no_workspace_objects.filter(id=finished_run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.RUNNING
    )
    running_response = _get_resume_plan(auth_client, finished_run.test_execution_id)
    assert running_response.status_code == status.HTTP_409_CONFLICT
    assert running_response.json()["code"] == "rerun_in_progress"

    # 3. Failed run where every call finished -> 409 nothing_to_resume.
    first_call, second_call = calls
    _result(finished_run, first_call)
    _result(finished_run, second_call)
    HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
        state=HostedHarnessJob.State.FAILED
    )
    TestExecution.no_workspace_objects.filter(id=finished_run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.FAILED
    )
    all_finished_response = _get_resume_plan(
        auth_client, finished_run.test_execution_id
    )
    assert all_finished_response.status_code == status.HTTP_409_CONFLICT
    assert all_finished_response.json()["code"] == "nothing_to_resume"

    # 4. Soft-deleted pinned version on a resumable run -> 409 resume_version_missing.
    HostedHarnessReceipt.no_workspace_objects.filter(
        job=finished_run, execution__call_execution=second_call
    ).delete()
    agent = AgentDefinition.objects.create(
        agent_name="Resume plan agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    pinned_agent_version = agent.create_version(
        description="Pinned",
        commit_message="Pinned",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
        agent_version=pinned_agent_version
    )
    AgentVersion.all_objects.filter(id=pinned_agent_version.id).update(deleted=True)
    missing_pin_response = _get_resume_plan(auth_client, finished_run.test_execution_id)
    assert missing_pin_response.status_code == status.HTTP_409_CONFLICT
    assert missing_pin_response.json()["code"] == "resume_version_missing"
    assert "agent version" in missing_pin_response.json()["detail"]

    # 5. Classic non-harness run -> 409 run_not_resumable.
    classic_run_test = RunTest.no_workspace_objects.create(
        name="Classic run",
        organization=organization,
        workspace=workspace,
    )
    classic_execution = TestExecution.no_workspace_objects.create(
        run_test=classic_run_test,
        status=TestExecution.ExecutionStatus.FAILED,
    )
    non_harness_response = _get_resume_plan(auth_client, classic_execution.id)
    assert non_harness_response.status_code == status.HTTP_409_CONFLICT
    assert non_harness_response.json()["code"] == "run_not_resumable"


def test_resume_plan_after_interrupted_resume_attempt(
    auth_client,
    interrupted_run,  # noqa: F811
    calls,  # noqa: F811
    workflow,  # noqa: F811
):
    _, unfinished_call = calls
    assert _resume(auth_client, interrupted_run).status_code == status.HTTP_202_ACCEPTED

    job = HostedHarnessJob.no_workspace_objects.get(id=interrupted_run.id)
    job.state = HostedHarnessJob.State.FAILED
    job.terminal_at = timezone.now()
    job.failure = _failure("infrastructure", "sandbox_lost")
    job.save(update_fields=["state", "terminal_at", "failure", "updated_at"])
    project_terminal_job_onto_run(job, job.terminal_at)

    # While grading (EVALUATING), resume-plan refuses with 409 rerun_in_progress.
    evaluating_response = _get_resume_plan(
        auth_client, interrupted_run.test_execution_id
    )
    assert evaluating_response.status_code == status.HTTP_409_CONFLICT
    assert evaluating_response.json()["code"] == "rerun_in_progress"

    settle_run(interrupted_run.test_execution_id)

    settled_response = _get_resume_plan(auth_client, interrupted_run.test_execution_id)
    assert settled_response.status_code == status.HTTP_200_OK, settled_response.content
    body = settled_response.json()
    unfinished_execution = HostedHarnessExecution.no_workspace_objects.get(
        job=interrupted_run, call_execution=unfinished_call
    )
    assert body["finished_count"] == 1
    assert body["unfinished"] == [
        {
            "scenario_key": unfinished_execution.execution_key,
            "scenario_name": "scenario-b",
            "trial_index": 1,
        }
    ]


def test_resume_plan_feature_flag_gating_and_org_allowlist(
    auth_client,
    organization,
    interrupted_run,  # noqa: F811
):
    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
    ):
        flag_off = _get_resume_plan(auth_client, interrupted_run.test_execution_id)
        assert flag_off.status_code == status.HTTP_404_NOT_FOUND
        assert flag_off.json()["code"] == "live_view_disabled"

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({str(organization.id)}),
    ):
        allowlisted = _get_resume_plan(auth_client, interrupted_run.test_execution_id)
        assert allowlisted.status_code == status.HTTP_200_OK

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({str(uuid.uuid4())}),
    ):
        other_allowlist = _get_resume_plan(
            auth_client, interrupted_run.test_execution_id
        )
        assert other_allowlist.status_code == status.HTTP_404_NOT_FOUND
        assert other_allowlist.json()["code"] == "live_view_disabled"


def test_resume_plan_auth_viewer_and_tenant_isolation(
    auth_client,
    user,
    organization,
    workspace,
    interrupted_run,  # noqa: F811
):
    # Unauthenticated caller is denied.
    unauthenticated_response = _get_resume_plan(
        APIClient(), interrupted_run.test_execution_id
    )
    assert unauthenticated_response.status_code in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    )

    # Viewers in the same org + workspace are allowed to read resume-plan.
    viewer = _viewer_client(organization, workspace)
    viewer_response = _get_resume_plan(viewer, interrupted_run.test_execution_id)
    assert viewer_response.status_code == status.HTTP_200_OK, viewer_response.content
    assert viewer_response.json()["finished_count"] == 1
    assert len(viewer_response.json()["unfinished"]) == 1

    # Unknown execution ID returns 404.
    unknown_response = _get_resume_plan(auth_client, uuid.uuid4())
    assert unknown_response.status_code == status.HTTP_404_NOT_FOUND

    # Cross-organization run returns 404.
    other_org = Organization.objects.create(name="Foreign org")
    other_org_workspace = Workspace.no_workspace_objects.create(
        name="Foreign workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    foreign_run_test = RunTest.no_workspace_objects.create(
        name="Foreign run",
        organization=other_org,
        workspace=other_org_workspace,
    )
    foreign_execution = TestExecution.no_workspace_objects.create(
        run_test=foreign_run_test,
        status=TestExecution.ExecutionStatus.FAILED,
    )
    assert (
        _get_resume_plan(auth_client, foreign_execution.id).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # Same-organization cross-workspace isolation (both directions) returns 404.
    other_workspace = Workspace.no_workspace_objects.create(
        name="Secondary workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_ws_run_test = RunTest.no_workspace_objects.create(
        name="Secondary workspace run",
        organization=organization,
        workspace=other_workspace,
    )
    other_ws_execution = TestExecution.no_workspace_objects.create(
        run_test=other_ws_run_test,
        status=TestExecution.ExecutionStatus.FAILED,
    )
    # Default workspace caller cannot read secondary workspace run.
    assert (
        _get_resume_plan(auth_client, other_ws_execution.id).status_code
        == status.HTTP_404_NOT_FOUND
    )
    # Secondary workspace caller cannot read default workspace run.
    auth_client.set_workspace(other_workspace)
    assert (
        _get_resume_plan(auth_client, interrupted_run.test_execution_id).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # Restore caller workspace and verify hidden fix check runs return 404.
    auth_client.set_workspace(workspace)
    agent = AgentDefinition.objects.create(
        agent_name="Fix check agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    base_version = agent.create_version(
        description="Base",
        commit_message="Base",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    fix_run = AgentFixRun.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=HostedHarnessJob.no_workspace_objects.get(
            id=interrupted_run.environment_id
        ),
        base_agent_version=base_version,
        request={},
    )
    HostedHarnessJob.no_workspace_objects.filter(id=interrupted_run.id).update(
        fix_run=fix_run, fix_label="c1-target"
    )
    assert (
        _get_resume_plan(auth_client, interrupted_run.test_execution_id).status_code
        == status.HTTP_404_NOT_FOUND
    )


@pytest.mark.django_db
def test_resume_plan_resolves_human_scenario_titles_and_retried_count(
    organization,
    workspace,
    interrupted_run,  # noqa: F811
):
    from simulate.selectors.run_resume import resume_plan, resume_state

    test_execution = TestExecution.no_workspace_objects.get(
        id=interrupted_run.test_execution_id
    )
    initial_plan = resume_plan(test_execution, interrupted_run)
    assert hasattr(initial_plan, "unfinished") and initial_plan.unfinished
    unfinished_key = initial_plan.unfinished[0]["scenario_key"]
    target = HostedHarnessExecution.no_workspace_objects.select_related(
        "source_scenario", "source_scenario__scenario", "call_execution"
    ).get(job=interrupted_run, execution_key=unfinished_key)
    HostedHarnessScenario.no_workspace_objects.filter(
        id=target.source_scenario_id
    ).update(name="evidence-5c9e632b011d")
    CallExecution.no_workspace_objects.filter(id=target.call_execution_id).update(
        call_metadata={
            **(target.call_execution.call_metadata or {}),
            "title": "Prevent duplicate refund on retry",
        }
    )
    plan = resume_plan(test_execution, interrupted_run)
    assert hasattr(plan, "unfinished")
    by_key = {row["scenario_key"]: row["scenario_name"] for row in plan.unfinished}
    assert by_key[target.execution_key] == "Prevent duplicate refund on retry"

    TestExecution.no_workspace_objects.filter(id=test_execution.id).update(
        execution_metadata={
            "resumes": [{"at": "2026-12-06T00:00:00Z", "by": None, "calls": 3}]
        }
    )
    test_execution.refresh_from_db()
    state = resume_state(test_execution, interrupted_run)
    assert state.retried_count == 3
