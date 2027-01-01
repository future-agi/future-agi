"""Tests for SimulationRunGroup create and read endpoints (LV-B12 / T19)."""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from temporalio.exceptions import WorkflowAlreadyStartedError

from accounts.models import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _member_client, _viewer_client
from simulate.constants.live_view import (
    LiveRunStatus,
    RunGroupMemberStatus,
    RunSubmitOutcomeCode,
)
from simulate.models import (
    CallExecution,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    SimulationRunGroup,
    SimulationRunGroupMember,
)
from simulate.models import (
    TestExecution as SimulationTestExecution,
)
from simulate.selectors.live_run import (
    build_live_run_snapshot,
    scoped_live_execution,
)
from simulate.serializers.live_view import (
    LiveRunCountsSerializer,
    LiveRunSnapshotSerializer,
    SimulationRunGroupCreateResponseSerializer,
    SimulationRunGroupDetailResponseSerializer,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    provision_scenarios,
    register_attempt,
    rerun_calls_in_run,
)
from simulate.services.run_groups import create_run_group, get_run_group_detail
from simulate.tests.test_harness_provider import _v1_payload

pytestmark = pytest.mark.django_db

RUN_GROUPS_URL = "/simulate/api/run-groups/"


@pytest.fixture(autouse=True)
def live_view_and_harness_settings(settings):
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()
    settings.HARNESS_PUBLIC_BASE_URL = "https://harness.example.test"
    settings.HARNESS_VERSIONING_ENABLED = False


def _make_environment(
    organization: Organization,
    workspace: Workspace,
    *,
    key: str,
    name: str,
    scenario_keys: tuple[str, ...] = ("scenario-a", "scenario-b"),
    ready: bool = True,
    with_snapshot: bool = True,
) -> HostedHarnessJob:
    payload = _v1_payload(scenario_count=max(len(scenario_keys), 1))
    payload.setdefault("metadata", {})["name"] = name
    environment, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=key,
        workspace=workspace,
    )
    environment.name = name
    environment.save(update_fields=["name", "updated_at"])

    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    if scenario_keys:
        provision_scenarios(
            attempt,
            {
                "operation": "provision",
                "name": name,
                "modality": "text",
                "personas": [
                    {
                        "scenario_key": scenario_key,
                        "name": scenario_key,
                        "role": "customer",
                        "situation": "Asks for support",
                        "outcome": "Agent resolves cleanly",
                        "persona": {"name": scenario_key},
                    }
                    for scenario_key in scenario_keys
                ],
            },
        )

    environment.refresh_from_db()
    updated_payload = dict(environment.payload)
    metadata = dict(updated_payload.get("metadata") or {})
    if with_snapshot:
        metadata["authoring_object_key"] = f"harness/environments/{key}.tar.gz"
    else:
        metadata.pop("authoring_object_key", None)
        metadata.pop("release_composition", None)
    updated_payload["metadata"] = metadata
    environment.payload = updated_payload
    if ready:
        environment.state = HostedHarnessJob.State.COMPLETED
        environment.current_stage = "completed"
    else:
        environment.state = HostedHarnessJob.State.PROVISIONING
        environment.current_stage = "provisioning"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    return environment


def _assert_counts_invariants(counts: dict) -> None:
    serializer = LiveRunCountsSerializer(data=counts)
    assert serializer.is_valid(), serializer.errors
    assert counts["done"] == counts["passed"] + counts["failed"] + counts["not_scored"]
    assert counts["total"] == (
        counts["queued"]
        + counts["running"]
        + counts["grading"]
        + counts["done"]
        + counts["interrupted"]
        + counts["not_started"]
    )


def _create_receipt(
    *,
    job: HostedHarnessJob,
    attempt,
    execution: HostedHarnessExecution,
    receipt_status: str,
    body: dict,
) -> HostedHarnessReceipt:
    return HostedHarnessReceipt.no_workspace_objects.create(
        job=job,
        attempt=attempt,
        scenario=execution.source_scenario,
        execution=execution,
        attempt_number=attempt.attempt_number,
        digest=f"sha256:{uuid.uuid4().hex}",
        status=receipt_status,
        body=body,
    )


def _create_event(
    *,
    attempt,
    sequence: int,
    event_type: str,
    scenario_key: str,
) -> HostedHarnessEvent:
    return HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"evt-{uuid.uuid4().hex}",
        attempt=attempt,
        sequence=sequence,
        stage="running",
        event_type=event_type,
        payload={"scenario_key": scenario_key},
        digest=f"sha256:{uuid.uuid4().hex}",
        emitted_at=timezone.now(),
        accepted=True,
    )


def test_create_and_read_multi_environment_run_group_success(
    auth_client, organization, workspace
):
    first_env = _make_environment(
        organization,
        workspace,
        key="group-ok-env-1",
        name="Customer Support Line",
        scenario_keys=("refund-a", "refund-b"),
    )
    second_env = _make_environment(
        organization,
        workspace,
        key="group-ok-env-2",
        name="Billing Escalation Desk",
        scenario_keys=("billing-a",),
    )

    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
    ) as start_workflow:
        create_response = auth_client.post(
            RUN_GROUPS_URL,
            {
                "environment_ids": [str(first_env.id), str(second_env.id)],
                "trials": 2,
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-group-success",
        )

    assert create_response.status_code == status.HTTP_202_ACCEPTED
    create_payload = create_response.json()
    create_serializer = SimulationRunGroupCreateResponseSerializer(data=create_payload)
    assert create_serializer.is_valid(), create_serializer.errors

    assert start_workflow.call_count == 2
    assert len(create_payload["runs"]) == 2
    assert create_payload["runs"][0]["environment_id"] == str(first_env.id)
    assert create_payload["runs"][0]["status"] == RunGroupMemberStatus.QUEUED
    assert create_payload["runs"][0]["run_test_id"] is not None
    assert create_payload["runs"][0]["test_execution_id"] is not None
    assert create_payload["runs"][0]["error"] is None
    assert create_payload["runs"][1]["environment_id"] == str(second_env.id)
    assert create_payload["runs"][1]["status"] == RunGroupMemberStatus.QUEUED

    group_id = create_payload["group_id"]
    first_job = HostedHarnessJob.no_workspace_objects.get(
        test_execution_id=create_payload["runs"][0]["test_execution_id"]
    )
    second_job = HostedHarnessJob.no_workspace_objects.get(
        test_execution_id=create_payload["runs"][1]["test_execution_id"]
    )
    assert str(first_job.run_group_id) == group_id
    assert first_job.run_group_position == 1
    assert str(second_job.run_group_id) == group_id
    assert second_job.run_group_position == 2

    detail_response = auth_client.get(f"{RUN_GROUPS_URL}{group_id}/")
    assert detail_response.status_code == status.HTTP_200_OK
    detail_payload = detail_response.json()
    detail_serializer = SimulationRunGroupDetailResponseSerializer(data=detail_payload)
    assert detail_serializer.is_valid(), detail_serializer.errors

    assert detail_payload["group_id"] == group_id
    assert detail_payload["member_count"] == 2
    first_member, second_member = detail_payload["members"]
    assert first_member["position"] == 1
    assert first_member["environment_name"] == "Customer Support Line"
    assert first_member["status"] == LiveRunStatus.QUEUED
    assert first_member["counts"]["total"] == 4
    assert first_member["counts"]["queued"] == 4
    _assert_counts_invariants(first_member["counts"])

    assert second_member["position"] == 2
    assert second_member["environment_name"] == "Billing Escalation Desk"
    assert second_member["status"] == LiveRunStatus.QUEUED
    assert second_member["counts"]["total"] == 2
    assert second_member["counts"]["queued"] == 2
    _assert_counts_invariants(second_member["counts"])


def test_partial_failure_reports_failed_member_while_healthy_members_launch(
    auth_client, organization, workspace
):
    healthy_first = _make_environment(
        organization,
        workspace,
        key="t19-healthy-1",
        name="Support Line",
        scenario_keys=("s1",),
    )
    not_ready = _make_environment(
        organization,
        workspace,
        key="t19-not-ready",
        name="Unready Billing",
        scenario_keys=("s1",),
        ready=False,
    )
    missing_snapshot = _make_environment(
        organization,
        workspace,
        key="t19-no-snapshot",
        name="Broken Snapshot",
        scenario_keys=("s1",),
        ready=True,
        with_snapshot=False,
    )
    healthy_last = _make_environment(
        organization,
        workspace,
        key="t19-healthy-2",
        name="Orders Desk",
        scenario_keys=("s1", "s2"),
    )

    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
    ) as start_workflow:
        response = auth_client.post(
            RUN_GROUPS_URL,
            {
                "environment_ids": [
                    str(healthy_first.id),
                    str(not_ready.id),
                    str(missing_snapshot.id),
                    str(healthy_last.id),
                ],
                "trials": 1,
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-partial-failure",
        )

    assert response.status_code == status.HTTP_202_ACCEPTED
    payload = response.json()
    assert SimulationRunGroupCreateResponseSerializer(data=payload).is_valid()
    assert start_workflow.call_count == 2

    runs = payload["runs"]
    assert runs[0]["status"] == RunGroupMemberStatus.QUEUED
    assert runs[0]["test_execution_id"] is not None
    assert runs[0]["error"] is None

    assert runs[1]["environment_id"] == str(not_ready.id)
    assert runs[1]["status"] == RunGroupMemberStatus.FAILED
    assert runs[1]["run_test_id"] is None
    assert runs[1]["test_execution_id"] is None
    assert runs[1]["error"]["code"] == "environment_not_ready"
    assert runs[1]["error"]["message"]

    assert runs[2]["environment_id"] == str(missing_snapshot.id)
    assert runs[2]["status"] == RunGroupMemberStatus.FAILED
    assert runs[2]["run_test_id"] is None
    assert runs[2]["test_execution_id"] is None
    assert runs[2]["error"]["code"] == "environment_snapshot_missing"

    assert runs[3]["status"] == RunGroupMemberStatus.QUEUED
    assert runs[3]["test_execution_id"] is not None

    detail_response = auth_client.get(f"{RUN_GROUPS_URL}{payload['group_id']}/")
    assert detail_response.status_code == status.HTTP_200_OK
    detail = detail_response.json()
    assert SimulationRunGroupDetailResponseSerializer(data=detail).is_valid()
    assert detail["member_count"] == 4

    assert [member["position"] for member in detail["members"]] == [1, 2, 3, 4]
    assert detail["members"][0]["status"] == LiveRunStatus.QUEUED
    assert detail["members"][0]["counts"]["total"] == 1
    assert detail["members"][1]["environment_name"] == "Unready Billing"
    assert detail["members"][1]["status"] == LiveRunStatus.FAILED
    assert detail["members"][1]["counts"] is None
    assert detail["members"][1]["error"]["code"] == "environment_not_ready"
    assert detail["members"][2]["environment_name"] == "Broken Snapshot"
    assert detail["members"][2]["status"] == LiveRunStatus.FAILED
    assert detail["members"][2]["counts"] is None
    assert detail["members"][2]["error"]["code"] == "environment_snapshot_missing"
    assert detail["members"][3]["status"] == LiveRunStatus.QUEUED
    assert detail["members"][3]["counts"]["total"] == 2


def test_confirmed_scheduler_refusal_cleans_up_only_refused_member(
    auth_client, organization, workspace
):
    first_env = _make_environment(
        organization, workspace, key="sched-env-1", name="First Env"
    )
    second_env = _make_environment(
        organization, workspace, key="sched-env-2", name="Second Env"
    )

    call_count = 0

    def refusing_dispatch(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise ConnectionRefusedError("temporal connection refused")

    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow",
        side_effect=refusing_dispatch,
    ):
        response = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(first_env.id), str(second_env.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-scheduler-partial",
        )

    assert response.status_code == status.HTTP_202_ACCEPTED
    payload = response.json()
    assert payload["runs"][0]["status"] == RunGroupMemberStatus.QUEUED
    assert payload["runs"][0]["test_execution_id"] is not None
    assert payload["runs"][1]["status"] == RunGroupMemberStatus.FAILED
    assert payload["runs"][1]["run_test_id"] is None
    assert payload["runs"][1]["test_execution_id"] is None
    assert payload["runs"][1]["error"]["code"] == RunSubmitOutcomeCode.RUN_NOT_CREATED
    # Compensating cleanup deleted the unstarted child run for second_env.
    assert (
        HostedHarnessJob.no_workspace_objects.filter(environment=second_env).count()
        == 0
    )

    detail = auth_client.get(f"{RUN_GROUPS_URL}{payload['group_id']}/").json()
    assert detail["members"][0]["status"] == LiveRunStatus.QUEUED
    assert detail["members"][1]["status"] == LiveRunStatus.FAILED
    assert detail["members"][1]["counts"] is None
    assert detail["members"][1]["error"]["code"] == RunSubmitOutcomeCode.RUN_NOT_CREATED


def test_uncertain_dispatch_timeout_preserves_visible_run_and_replay_identity(
    auth_client, organization, workspace
):
    first_env = _make_environment(
        organization, workspace, key="ack-env-1", name="Healthy Env"
    )
    second_env = _make_environment(
        organization, workspace, key="ack-env-2", name="Ack Lost Env"
    )

    call_count = 0

    def timeout_on_second(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise TimeoutError("temporal ack lost after workflow accepted")

    body = {"environment_ids": [str(first_env.id), str(second_env.id)], "trials": 1}
    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow",
        side_effect=timeout_on_second,
    ) as start_workflow:
        first_response = auth_client.post(
            RUN_GROUPS_URL,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-ack-lost",
        )
        replay_response = auth_client.post(
            RUN_GROUPS_URL,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-ack-lost",
        )

    assert first_response.status_code == status.HTTP_202_ACCEPTED
    assert replay_response.status_code == status.HTTP_202_ACCEPTED
    payload = first_response.json()
    assert replay_response.json() == payload
    assert start_workflow.call_count == 2

    # Member 2 was NOT hidden or deleted despite the lost ack: both POST and replay
    # keep its visible run IDs so LV-B7's queued-run sweeper can reconcile dispatch.
    second_run = payload["runs"][1]
    assert second_run["environment_id"] == str(second_env.id)
    assert second_run["status"] == RunGroupMemberStatus.QUEUED
    assert second_run["run_test_id"] is not None
    assert second_run["test_execution_id"] is not None
    assert second_run["error"] is None

    second_job = HostedHarnessJob.no_workspace_objects.get(
        test_execution_id=second_run["test_execution_id"]
    )
    assert second_job.state == HostedHarnessJob.State.QUEUED
    assert str(second_job.run_group_id) == payload["group_id"]
    assert second_job.run_group_position == 2

    detail = auth_client.get(f"{RUN_GROUPS_URL}{payload['group_id']}/").json()
    assert detail["members"][1]["test_execution_id"] == second_run["test_execution_id"]
    assert detail["members"][1]["status"] == LiveRunStatus.QUEUED
    assert detail["members"][1]["counts"]["total"] == 2
    assert detail["members"][1]["counts"]["queued"] == 2
    assert detail["members"][1]["error"] is None
    _assert_counts_invariants(detail["members"][1]["counts"])


def test_idempotency_replay_returns_same_group_and_rejects_mismatched_payload(
    auth_client, organization, workspace
):
    healthy = _make_environment(
        organization, workspace, key="idem-healthy", name="Healthy Env"
    )
    not_ready = _make_environment(
        organization,
        workspace,
        key="idem-not-ready",
        name="Not Ready Env",
        ready=False,
    )
    body = {
        "environment_ids": [str(healthy.id), str(not_ready.id)],
        "trials": 1,
    }

    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
    ) as start_workflow:
        first_response = auth_client.post(
            RUN_GROUPS_URL,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-replay-key",
        )
        replay_response = auth_client.post(
            RUN_GROUPS_URL,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-replay-key",
        )
        conflict_response = auth_client.post(
            RUN_GROUPS_URL,
            {**body, "trials": 2},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-replay-key",
        )

    assert first_response.status_code == status.HTTP_202_ACCEPTED
    assert replay_response.status_code == status.HTTP_202_ACCEPTED
    assert replay_response.json() == first_response.json()
    assert start_workflow.call_count == 1
    assert SimulationRunGroup.no_workspace_objects.count() == 1
    assert SimulationRunGroupMember.no_workspace_objects.count() == 2

    assert conflict_response.status_code == status.HTTP_409_CONFLICT
    assert conflict_response.json()["code"] == "idempotency_conflict"


def test_missing_idempotency_key_and_duplicate_environments_rejected(
    auth_client, organization, workspace
):
    env = _make_environment(organization, workspace, key="val-env", name="Valid Env")

    missing_key = auth_client.post(
        RUN_GROUPS_URL,
        {"environment_ids": [str(env.id)], "trials": 1},
        format="json",
    )
    assert missing_key.status_code == status.HTTP_400_BAD_REQUEST
    assert missing_key.json()["code"] == "idempotency_key_required"

    duplicate_envs = auth_client.post(
        RUN_GROUPS_URL,
        {"environment_ids": [str(env.id), str(env.id)], "trials": 1},
        format="json",
        HTTP_IDEMPOTENCY_KEY="idem-dup-env",
    )
    assert duplicate_envs.status_code == status.HTTP_400_BAD_REQUEST
    assert duplicate_envs.json()["code"] == "duplicate_environment_ids"


def test_cross_org_and_cross_workspace_isolation(
    auth_client, user, organization, workspace
):
    own_env = _make_environment(
        organization, workspace, key="iso-own-env", name="Own Env"
    )
    other_org = Organization.objects.create(name="Other Org")
    other_org_workspace = Workspace.no_workspace_objects.create(
        organization=other_org,
        name="Other Default",
        is_default=True,
        is_active=True,
        created_by=user,
    )
    other_org_env = _make_environment(
        other_org, other_org_workspace, key="iso-other-org-env", name="Foreign Env"
    )
    sibling_workspace = Workspace.no_workspace_objects.create(
        organization=organization,
        name="Second Workspace",
        is_default=False,
        is_active=True,
        created_by=user,
    )
    sibling_env = _make_environment(
        organization, sibling_workspace, key="iso-sibling-env", name="Sibling Env"
    )

    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
    ) as start_workflow:
        cross_org_post = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(own_env.id), str(other_org_env.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-cross-org",
        )
        cross_ws_post = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(own_env.id), str(sibling_env.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-cross-ws",
        )

    assert cross_org_post.status_code == status.HTTP_404_NOT_FOUND
    assert cross_org_post.json()["code"] == "environment_not_found"
    assert cross_ws_post.status_code == status.HTTP_404_NOT_FOUND
    assert cross_ws_post.json()["code"] == "environment_not_found"
    assert start_workflow.call_count == 0
    assert SimulationRunGroup.no_workspace_objects.count() == 0

    with patch("simulate.services.run_groups.start_hosted_harness_gateway_workflow"):
        created = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(own_env.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-own-group",
        )
    assert created.status_code == status.HTTP_202_ACCEPTED
    group_id = created.json()["group_id"]

    other_org_client = _member_client(other_org, other_org_workspace)
    foreign_get = other_org_client.get(f"{RUN_GROUPS_URL}{group_id}/")
    assert foreign_get.status_code == status.HTTP_404_NOT_FOUND

    sibling_ws_client = _member_client(organization, sibling_workspace)
    sibling_get = sibling_ws_client.get(f"{RUN_GROUPS_URL}{group_id}/")
    assert sibling_get.status_code == status.HTTP_404_NOT_FOUND


def test_viewer_denied_on_post_and_allowed_on_get(auth_client, organization, workspace):
    env = _make_environment(organization, workspace, key="rbac-env", name="RBAC Env")
    viewer = _viewer_client(organization, workspace)

    post_response = viewer.post(
        RUN_GROUPS_URL,
        {"environment_ids": [str(env.id)], "trials": 1},
        format="json",
        HTTP_IDEMPOTENCY_KEY="idem-viewer-post",
    )
    assert post_response.status_code == status.HTTP_403_FORBIDDEN

    with patch("simulate.services.run_groups.start_hosted_harness_gateway_workflow"):
        created = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(env.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-member-post",
        )
    assert created.status_code == status.HTTP_202_ACCEPTED
    group_id = created.json()["group_id"]

    get_response = viewer.get(f"{RUN_GROUPS_URL}{group_id}/")
    assert get_response.status_code == status.HTTP_200_OK
    assert get_response.json()["group_id"] == group_id
    assert get_response.json()["member_count"] == 1


def test_feature_flag_gates_post_and_get_and_supports_org_allowlist(
    auth_client, organization, workspace
):
    env = _make_environment(organization, workspace, key="flag-env", name="Flag Env")

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
    ):
        post_off = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(env.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-flag-off",
        )
        get_off = auth_client.get(f"{RUN_GROUPS_URL}{uuid.uuid4()}/")

    assert post_off.status_code == status.HTTP_404_NOT_FOUND
    assert post_off.json()["code"] == "live_view_disabled"
    assert get_off.status_code == status.HTTP_404_NOT_FOUND
    assert get_off.json()["code"] == "live_view_disabled"

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({str(organization.id)}),
    ):
        with patch(
            "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
        ):
            post_allow = auth_client.post(
                RUN_GROUPS_URL,
                {"environment_ids": [str(env.id)], "trials": 1},
                format="json",
                HTTP_IDEMPOTENCY_KEY="idem-flag-allowlist",
            )
        assert post_allow.status_code == status.HTTP_202_ACCEPTED
        get_allow = auth_client.get(f"{RUN_GROUPS_URL}{post_allow.json()['group_id']}/")
        assert get_allow.status_code == status.HTTP_200_OK


def test_live_counts_invariants_across_running_and_stopped_members(
    auth_client, organization, workspace
):
    running_env = _make_environment(
        organization,
        workspace,
        key="counts-running-env",
        name="Live Voice Agent",
        scenario_keys=("t1", "t2", "t3", "t4", "t5", "t6", "t7", "t8"),
    )
    stopped_env = _make_environment(
        organization,
        workspace,
        key="counts-stopped-env",
        name="Stopped Sandbox Agent",
        scenario_keys=("s1", "s2", "s3", "s4"),
    )

    with patch("simulate.services.run_groups.start_hosted_harness_gateway_workflow"):
        created = auth_client.post(
            RUN_GROUPS_URL,
            {
                "environment_ids": [str(running_env.id), str(stopped_env.id)],
                "trials": 1,
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-live-counts",
        )
    assert created.status_code == status.HTTP_202_ACCEPTED
    group_id = created.json()["group_id"]
    runs = created.json()["runs"]

    running_job = HostedHarnessJob.no_workspace_objects.get(
        test_execution_id=runs[0]["test_execution_id"]
    )
    running_job.state = HostedHarnessJob.State.RUNNING
    running_job.save(update_fields=["state", "updated_at"])
    running_attempt = register_attempt(
        running_job.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    running_execs = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=running_job).order_by(
            "source_scenario__scenario_key"
        )
    )
    # Trial 1: live event AND landed passed receipt -> must count as done+passed, never running.
    _create_event(
        attempt=running_attempt,
        sequence=1,
        event_type="scenario_started",
        scenario_key=running_execs[0].execution_key,
    )
    _create_receipt(
        job=running_job,
        attempt=running_attempt,
        execution=running_execs[0],
        receipt_status="passed",
        body={"call": {"duration_seconds": 30}, "sub_goals": []},
    )
    # Trial 2: landed failed receipt -> done+failed.
    _create_receipt(
        job=running_job,
        attempt=running_attempt,
        execution=running_execs[1],
        receipt_status="failed",
        body={"call": {"duration_seconds": 20}, "sub_goals": []},
    )
    # Trial 3: completed-but-unscorable (grading error after call) -> done+not_scored.
    _create_receipt(
        job=running_job,
        attempt=running_attempt,
        execution=running_execs[2],
        receipt_status="error",
        body={
            "call": {"duration_seconds": 15},
            "failure": {"domain": "grading", "code": "judge_timeout"},
        },
    )
    # Trial 4: grading event, no receipt -> grading.
    _create_event(
        attempt=running_attempt,
        sequence=2,
        event_type="scenario_started",
        scenario_key=running_execs[3].execution_key,
    )
    _create_event(
        attempt=running_attempt,
        sequence=3,
        event_type="scenario_grading",
        scenario_key=running_execs[3].execution_key,
    )
    # Trial 5: active running turn event, no receipt -> running.
    _create_event(
        attempt=running_attempt,
        sequence=4,
        event_type="scenario_started",
        scenario_key=running_execs[4].execution_key,
    )
    _create_event(
        attempt=running_attempt,
        sequence=5,
        event_type="scenario_turn",
        scenario_key=running_execs[4].execution_key,
    )
    # Trial 6: no events or receipt -> queued.
    # Trials 7 and 8: evidence lost after the call, sealed now and before ingest settled its domain -> done+not_scored.
    for execution, domain in zip(
        running_execs[6:], ("artifact", "simulator"), strict=True
    ):
        _create_receipt(
            job=running_job,
            attempt=running_attempt,
            execution=execution,
            receipt_status="errored",
            body={
                "call": {"duration_seconds": 15},
                "failure": {"domain": domain, "code": "evidence_missing"},
            },
        )

    stopped_job = HostedHarnessJob.no_workspace_objects.get(
        test_execution_id=runs[1]["test_execution_id"]
    )
    now = timezone.now()
    stopped_job.state = HostedHarnessJob.State.CANCELED
    stopped_job.cancel_requested_at = now
    stopped_job.cancel_confirmed_at = now
    stopped_job.cancel_confirmed_by = HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT
    stopped_job.save(
        update_fields=[
            "state",
            "cancel_requested_at",
            "cancel_confirmed_at",
            "cancel_confirmed_by",
            "updated_at",
        ]
    )
    stopped_attempt = register_attempt(
        stopped_job.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    stopped_execs = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=stopped_job).order_by(
            "source_scenario__scenario_key"
        )
    )
    # Stopped trial 1: passed receipt -> done+passed.
    _create_receipt(
        job=stopped_job,
        attempt=stopped_attempt,
        execution=stopped_execs[0],
        receipt_status="passed",
        body={"call": {"duration_seconds": 12}},
    )
    # Stopped trial 2: connectivity failure receipt -> interrupted (not done, not failed).
    _create_receipt(
        job=stopped_job,
        attempt=stopped_attempt,
        execution=stopped_execs[1],
        receipt_status="error",
        body={
            "call": None,
            "failure": {"domain": "connectivity", "code": "provider_rate_limited"},
        },
    )
    # Stopped trial 3: started event, no receipt when stopped -> interrupted.
    _create_event(
        attempt=stopped_attempt,
        sequence=1,
        event_type="scenario_started",
        scenario_key=stopped_execs[2].execution_key,
    )
    # Stopped trial 4: never started -> not_started.

    detail_response = auth_client.get(f"{RUN_GROUPS_URL}{group_id}/")
    assert detail_response.status_code == status.HTTP_200_OK
    detail = detail_response.json()
    assert SimulationRunGroupDetailResponseSerializer(data=detail).is_valid()

    running_member, stopped_member = detail["members"]
    assert running_member["status"] == LiveRunStatus.RUNNING
    assert running_member["counts"] == {
        "total": 8,
        "queued": 1,
        "running": 1,
        "grading": 1,
        "done": 5,
        "passed": 1,
        "failed": 1,
        "not_scored": 3,
        "interrupted": 0,
        "not_started": 0,
    }
    _assert_counts_invariants(running_member["counts"])

    assert stopped_member["status"] == LiveRunStatus.STOPPED
    assert stopped_member["counts"] == {
        "total": 4,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 1,
        "passed": 1,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 2,
        "not_started": 1,
    }
    _assert_counts_invariants(stopped_member["counts"])


def test_group_detail_query_count_is_bounded_without_n_plus_1(
    auth_client, organization, workspace
):
    envs = [
        _make_environment(
            organization,
            workspace,
            key=f"n1-env-{index}",
            name=f"Env {index}",
            scenario_keys=("s1",),
        )
        for index in range(5)
    ]

    with patch("simulate.services.run_groups.start_hosted_harness_gateway_workflow"):
        small_group = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(envs[0].id), str(envs[1].id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-n1-small",
        ).json()["group_id"]
        large_group = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(env.id) for env in envs], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-n1-large",
        ).json()["group_id"]

    with CaptureQueriesContext(connection) as small_queries:
        small_response = auth_client.get(f"{RUN_GROUPS_URL}{small_group}/")
    with CaptureQueriesContext(connection) as large_queries:
        large_response = auth_client.get(f"{RUN_GROUPS_URL}{large_group}/")

    assert small_response.status_code == status.HTTP_200_OK
    assert large_response.status_code == status.HTTP_200_OK
    assert len(large_queries) == len(small_queries)
    assert len(large_queries) <= 10


def test_derived_stop_and_interrupted_member_statuses(
    auth_client, organization, workspace
):
    env_stop_req = _make_environment(
        organization, workspace, key="st-stop-req", name="Stop Req"
    )
    env_unconfirmed = _make_environment(
        organization, workspace, key="st-unconf", name="Stop Unconfirmed"
    )
    env_cleanup_failed = _make_environment(
        organization, workspace, key="st-cleanup", name="Cleanup Failed"
    )
    env_interrupted = _make_environment(
        organization, workspace, key="st-interrupted", name="Interrupted"
    )

    with patch("simulate.services.run_groups.start_hosted_harness_gateway_workflow"):
        created = auth_client.post(
            RUN_GROUPS_URL,
            {
                "environment_ids": [
                    str(env_stop_req.id),
                    str(env_unconfirmed.id),
                    str(env_cleanup_failed.id),
                    str(env_interrupted.id),
                ],
                "trials": 1,
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-status-matrix",
        ).json()

    now = timezone.now()
    jobs = [
        HostedHarnessJob.no_workspace_objects.get(
            test_execution_id=run["test_execution_id"]
        )
        for run in created["runs"]
    ]

    jobs[0].state = HostedHarnessJob.State.RUNNING
    jobs[0].cancel_requested_at = now
    jobs[0].save(update_fields=["state", "cancel_requested_at", "updated_at"])

    jobs[1].state = HostedHarnessJob.State.CANCELED
    jobs[1].cancel_requested_at = now
    jobs[1].cancel_confirmed_by = HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_OPEN
    jobs[1].save(
        update_fields=[
            "state",
            "cancel_requested_at",
            "cancel_confirmed_by",
            "updated_at",
        ]
    )

    jobs[2].state = HostedHarnessJob.State.CANCELED
    jobs[2].cancel_requested_at = now
    jobs[2].cancel_confirmed_by = HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED
    jobs[2].save(
        update_fields=[
            "state",
            "cancel_requested_at",
            "cancel_confirmed_by",
            "updated_at",
        ]
    )

    interrupted_attempt = register_attempt(
        jobs[3].id, endpoint_base_url="https://harness.example.test"
    ).attempt
    interrupted_execs = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=jobs[3]).order_by(
            "source_scenario__scenario_key"
        )
    )
    _create_receipt(
        job=jobs[3],
        attempt=interrupted_attempt,
        execution=interrupted_execs[0],
        receipt_status="passed",
        body={"call": {"duration_seconds": 10}},
    )
    CallExecution.no_workspace_objects.filter(
        id=interrupted_execs[1].call_execution_id
    ).update(started_at=now)
    jobs[3].refresh_from_db()
    jobs[3].state = HostedHarnessJob.State.FAILED
    jobs[3].failure = {"domain": "infrastructure", "code": "sandbox_disappeared"}
    jobs[3].save(update_fields=["state", "failure", "updated_at"])

    detail = auth_client.get(f"{RUN_GROUPS_URL}{created['group_id']}/").json()
    assert [member["status"] for member in detail["members"]] == [
        LiveRunStatus.STOP_REQUESTED,
        LiveRunStatus.STOP_UNCONFIRMED,
        LiveRunStatus.CLEANUP_FAILED,
        LiveRunStatus.INTERRUPTED,
    ]
    assert detail["members"][3]["counts"] == {
        "total": 2,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 1,
        "passed": 1,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 1,
        "not_started": 0,
    }


def test_queued_rerun_ignores_stale_events_from_prior_canceled_attempt(
    auth_client, organization, workspace
):
    env = _make_environment(
        organization,
        workspace,
        key="rerun-stale-env",
        name="Resumed Env",
        scenario_keys=("s1", "s2"),
    )
    with patch("simulate.services.run_groups.start_hosted_harness_gateway_workflow"):
        created = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(env.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-rerun-stale",
        ).json()

    job = HostedHarnessJob.no_workspace_objects.get(
        test_execution_id=created["runs"][0]["test_execution_id"]
    )
    prior_attempt = register_attempt(
        job.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    execs = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=job).order_by(
            "source_scenario__scenario_key"
        )
    )
    _create_receipt(
        job=job,
        attempt=prior_attempt,
        execution=execs[0],
        receipt_status="passed",
        body={"call": {"duration_seconds": 8}},
    )
    _create_event(
        attempt=prior_attempt,
        sequence=1,
        event_type="scenario_started",
        scenario_key=execs[1].execution_key,
    )
    prior_attempt.state = prior_attempt.State.CANCELED
    prior_attempt.save(update_fields=["state", "updated_at"])
    job.refresh_from_db()
    job.state = HostedHarnessJob.State.QUEUED
    job.cancel_requested_at = None
    job.cancel_confirmed_at = None
    job.cancel_confirmed_by = ""
    job.save(
        update_fields=[
            "state",
            "cancel_requested_at",
            "cancel_confirmed_at",
            "cancel_confirmed_by",
            "updated_at",
        ]
    )

    detail = auth_client.get(f"{RUN_GROUPS_URL}{created['group_id']}/").json()
    member = detail["members"][0]
    assert member["status"] == LiveRunStatus.QUEUED
    assert member["counts"] == {
        "total": 2,
        "queued": 1,
        "running": 0,
        "grading": 0,
        "done": 1,
        "passed": 1,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 0,
        "not_started": 0,
    }
    _assert_counts_invariants(member["counts"])


@pytest.mark.django_db(transaction=True)
def test_concurrent_conflicting_payload_rejected_before_any_dispatch(
    user, organization, workspace
):
    first_env = _make_environment(
        organization, workspace, key="race-env-1", name="Race Env 1"
    )
    second_env = _make_environment(
        organization, workspace, key="race-env-2", name="Race Env 2"
    )
    conflicting_env = _make_environment(
        organization, workspace, key="race-env-3", name="Conflicting Env 3"
    )

    first_dispatch_entered = threading.Event()
    release_first_dispatch = threading.Event()
    dispatched_job_ids: list[str] = []
    dispatched_lock = threading.Lock()
    results: dict[str, object] = {}

    def gated_dispatch(job_id, *args, **kwargs):
        with dispatched_lock:
            dispatched_job_ids.append(job_id)
        if not first_dispatch_entered.is_set():
            first_dispatch_entered.set()
            assert release_first_dispatch.wait(timeout=10)

    def run_winner():
        try:
            results["winner"] = create_run_group(
                organization=organization,
                workspace=workspace,
                user=user,
                idempotency_key="idem-concurrent-conflict",
                environment_ids=[first_env.id, second_env.id],
                trials=1,
            )
        except Exception as exc:
            results["winner_error"] = exc
        finally:
            connection.close()

    def run_conflicting():
        try:
            create_run_group(
                organization=organization,
                workspace=workspace,
                user=user,
                idempotency_key="idem-concurrent-conflict",
                environment_ids=[conflicting_env.id],
                trials=1,
            )
            results["loser"] = "unexpected_success"
        except HostedHarnessError as exc:
            results["loser_error"] = exc
        finally:
            connection.close()

    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow",
        side_effect=gated_dispatch,
    ):
        winner_thread = threading.Thread(target=run_winner)
        winner_thread.start()
        assert first_dispatch_entered.wait(timeout=10)

        loser_thread = threading.Thread(target=run_conflicting)
        loser_thread.start()
        loser_thread.join(timeout=10)
        assert not loser_thread.is_alive()

        # The conflicting request failed with 409 BEFORE the winner even finished
        # dispatching, and launched zero runs for conflicting_env.
        assert (
            HostedHarnessJob.no_workspace_objects.filter(
                environment=conflicting_env
            ).count()
            == 0
        )

        release_first_dispatch.set()
        winner_thread.join(timeout=10)
        assert not winner_thread.is_alive()

    assert "winner_error" not in results, results.get("winner_error")
    loser_error = results.get("loser_error")
    assert isinstance(loser_error, HostedHarnessError)
    assert loser_error.status_code == 409
    assert loser_error.code == "idempotency_conflict"
    assert len(dispatched_job_ids) == 2
    assert (
        HostedHarnessJob.no_workspace_objects.filter(
            environment=conflicting_env
        ).count()
        == 0
    )


def test_replay_recovers_remaining_members_after_partial_progress(
    auth_client, organization, workspace
):
    first_env = _make_environment(
        organization, workspace, key="recover-env-1", name="Recover Env 1"
    )
    second_env = _make_environment(
        organization, workspace, key="recover-env-2", name="Recover Env 2"
    )
    body = {"environment_ids": [str(first_env.id), str(second_env.id)], "trials": 1}

    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
    ) as start_workflow:
        initial = auth_client.post(
            RUN_GROUPS_URL,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-partial-recovery",
        )
        assert initial.status_code == status.HTTP_202_ACCEPTED
        assert start_workflow.call_count == 2
        group_id = initial.json()["group_id"]
        first_exec_id = initial.json()["runs"][0]["test_execution_id"]

        # Simulate a crash right after member 1 was persisted and before member 2.
        second_member = SimulationRunGroupMember.no_workspace_objects.get(
            group_id=group_id, position=2
        )
        second_job = second_member.job
        SimulationRunGroupMember._base_manager.filter(id=second_member.id).delete()
        if second_job is not None:
            HostedHarnessJob._base_manager.filter(id=second_job.id).delete()

        recovered = auth_client.post(
            RUN_GROUPS_URL,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-partial-recovery",
        )

    assert recovered.status_code == status.HTTP_202_ACCEPTED
    recovered_payload = recovered.json()
    assert recovered_payload["group_id"] == group_id
    assert recovered_payload["runs"][0]["test_execution_id"] == first_exec_id
    assert recovered_payload["runs"][1]["test_execution_id"] is not None
    # Member 1 was NOT re-dispatched; only missing member 2 launched.
    assert start_workflow.call_count == 3


def test_real_in_place_rerun_excludes_superseded_receipt_until_replacement_lands(
    auth_client, organization, workspace
):
    env = _make_environment(
        organization,
        workspace,
        key="real-rerun-env",
        name="In-Place Rerun Env",
        scenario_keys=("s1", "s2"),
    )

    with patch("simulate.services.run_groups.start_hosted_harness_gateway_workflow"):
        created = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(env.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-real-rerun",
        ).json()

    group_id = created["group_id"]
    job = HostedHarnessJob.no_workspace_objects.get(
        test_execution_id=created["runs"][0]["test_execution_id"]
    )
    execution = SimulationTestExecution.no_workspace_objects.get(
        id=job.test_execution_id
    )
    attempt_one = register_attempt(
        job.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    execs = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=job).order_by(
            "source_scenario__scenario_key"
        )
    )
    _create_receipt(
        job=job,
        attempt=attempt_one,
        execution=execs[0],
        receipt_status="passed",
        body={"call": {"duration_seconds": 14}},
    )
    _create_receipt(
        job=job,
        attempt=attempt_one,
        execution=execs[1],
        receipt_status="failed",
        body={"call": {"duration_seconds": 18}},
    )
    attempt_one.state = attempt_one.State.COMPLETED
    attempt_one.save(update_fields=["state", "updated_at"])
    job.refresh_from_db()
    job.state = HostedHarnessJob.State.COMPLETED
    job.save(update_fields=["state", "updated_at"])
    execution.status = SimulationTestExecution.ExecutionStatus.COMPLETED
    execution.save(update_fields=["status", "updated_at"])

    before_rerun = auth_client.get(f"{RUN_GROUPS_URL}{group_id}/").json()["members"][0]
    assert before_rerun["status"] == LiveRunStatus.COMPLETED
    assert before_rerun["counts"] == {
        "total": 2,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 2,
        "passed": 1,
        "failed": 1,
        "not_scored": 0,
        "interrupted": 0,
        "not_started": 0,
    }

    # Trigger a real in-place rerun of the failed call (s2); its old attempt-1
    # receipt remains in HostedHarnessReceipt until attempt 2 replaces it.
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
    ):
        rerun_calls_in_run(execution, [execs[1].call_execution_id])

    assert HostedHarnessReceipt.no_workspace_objects.filter(
        job=job, execution=execs[1], attempt_number=1
    ).exists()

    # Phase 1: rerun queued before attempt 2 starts -> s1 stays done/passed, s2 is queued.
    queued_member = auth_client.get(f"{RUN_GROUPS_URL}{group_id}/").json()["members"][0]
    assert queued_member["status"] == LiveRunStatus.QUEUED
    assert queued_member["counts"] == {
        "total": 2,
        "queued": 1,
        "running": 0,
        "grading": 0,
        "done": 1,
        "passed": 1,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 0,
        "not_started": 0,
    }
    _assert_counts_invariants(queued_member["counts"])

    # Phase 2: attempt 2 starts s2 -> s2 shows running while superseded attempt-1 receipt is ignored.
    attempt_two = register_attempt(
        job.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    assert attempt_two.attempt_number == 2
    job.refresh_from_db()
    job.state = HostedHarnessJob.State.RUNNING
    job.save(update_fields=["state", "updated_at"])
    _create_event(
        attempt=attempt_two,
        sequence=1,
        event_type="scenario_started",
        scenario_key=execs[1].execution_key,
    )

    running_member = auth_client.get(f"{RUN_GROUPS_URL}{group_id}/").json()["members"][
        0
    ]
    assert running_member["status"] == LiveRunStatus.RUNNING
    assert running_member["counts"] == {
        "total": 2,
        "queued": 0,
        "running": 1,
        "grading": 0,
        "done": 1,
        "passed": 1,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 0,
        "not_started": 0,
    }
    _assert_counts_invariants(running_member["counts"])

    # Phase 3: attempt 2 replaces s2's receipt -> both trials done/passed.
    HostedHarnessReceipt.no_workspace_objects.filter(
        job=job, execution=execs[1]
    ).update(
        attempt=attempt_two,
        attempt_number=2,
        status="passed",
        body={"call": {"duration_seconds": 11}},
    )
    job.state = HostedHarnessJob.State.COMPLETED
    job.save(update_fields=["state", "updated_at"])

    finished_member = auth_client.get(f"{RUN_GROUPS_URL}{group_id}/").json()["members"][
        0
    ]
    assert finished_member["status"] == LiveRunStatus.COMPLETED
    assert finished_member["counts"] == {
        "total": 2,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 2,
        "passed": 2,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 0,
        "not_started": 0,
    }
    _assert_counts_invariants(finished_member["counts"])


@pytest.mark.django_db(transaction=True)
def test_concurrent_identical_payload_fails_closed_without_redis_and_hides_unconfirmed_run(
    user, organization, workspace
):
    refused_env = _make_environment(
        organization, workspace, key="same-race-refused", name="Refused Env"
    )
    healthy_env = _make_environment(
        organization, workspace, key="same-race-healthy", name="Healthy Env"
    )

    from simulate.services import run_groups as run_groups_module

    # Ownership is Postgres-fenced; run_groups must not depend on Redis or local lock fallback.
    assert not hasattr(run_groups_module, "distributed_lock_manager")

    first_dispatch_entered = threading.Event()
    second_request_finished = threading.Event()
    results: dict[str, object] = {}
    dispatched_envs: list[str] = []
    dispatched_guard = threading.Lock()

    def dispatch_side_effect(job_id, *args, **kwargs):
        child = HostedHarnessJob.no_workspace_objects.get(id=job_id)
        with dispatched_guard:
            dispatched_envs.append(str(child.environment_id))
        if child.environment_id == refused_env.id:
            first_dispatch_entered.set()
            assert second_request_finished.wait(timeout=10)
            raise ConnectionRefusedError("temporal connection refused")

    def run_worker_a():
        try:
            results["a"] = create_run_group(
                organization=organization,
                workspace=workspace,
                user=user,
                idempotency_key="idem-same-payload-refusal-race",
                environment_ids=[refused_env.id, healthy_env.id],
                trials=1,
            )
        except Exception as exc:
            results["a_error"] = exc
        finally:
            connection.close()

    def run_worker_b():
        try:
            results["b"] = create_run_group(
                organization=organization,
                workspace=workspace,
                user=user,
                idempotency_key="idem-same-payload-refusal-race",
                environment_ids=[refused_env.id, healthy_env.id],
                trials=1,
            )
        except Exception as exc:
            results["b_error"] = exc
        finally:
            second_request_finished.set()
            connection.close()

    with (
        patch(
            "tfc.utils.distributed_locks.distributed_lock_manager.lock",
            side_effect=AssertionError("distributed_lock_manager must not be used"),
        ),
        patch(
            "simulate.services.run_groups.start_hosted_harness_gateway_workflow",
            side_effect=dispatch_side_effect,
        ),
    ):
        thread_a = threading.Thread(target=run_worker_a)
        thread_b = threading.Thread(target=run_worker_b)
        thread_a.start()
        assert first_dispatch_entered.wait(timeout=10)

        # While Worker A is still dispatching position 1, GET must NOT expose the
        # unconfirmed child run IDs.
        group = SimulationRunGroup.no_workspace_objects.get(
            idempotency_key="idem-same-payload-refusal-race"
        )
        in_flight_detail = get_run_group_detail(
            group_id=group.id,
            organization=organization,
            workspace=workspace,
        )
        assert in_flight_detail is not None
        assert in_flight_detail["members"][0]["status"] == LiveRunStatus.QUEUED
        assert in_flight_detail["members"][0]["run_test_id"] is None
        assert in_flight_detail["members"][0]["test_execution_id"] is None
        assert in_flight_detail["members"][0]["counts"] is None
        assert in_flight_detail["members"][0]["error"] is None

        thread_b.start()
        thread_b.join(timeout=15)
        thread_a.join(timeout=15)
        assert not thread_a.is_alive()
        assert not thread_b.is_alive()

    # Worker B failed closed with retryable 409 instead of attaching Worker A's
    # unconfirmed child as queued.
    assert "b" not in results
    worker_b_error = results["b_error"]
    assert isinstance(worker_b_error, HostedHarnessError)
    assert worker_b_error.code == "run_group_in_progress"
    assert worker_b_error.status_code == status.HTTP_409_CONFLICT
    assert worker_b_error.retryable is True

    # Worker A completed confirmed refusal cleanup and launched the healthy sibling.
    assert "a_error" not in results, results.get("a_error")
    result_a = results["a"]
    assert result_a["runs"][0]["status"] == RunGroupMemberStatus.FAILED
    assert result_a["runs"][0]["run_test_id"] is None
    assert result_a["runs"][0]["test_execution_id"] is None
    assert result_a["runs"][0]["error"]["code"] == RunSubmitOutcomeCode.RUN_NOT_CREATED
    assert (
        HostedHarnessJob.no_workspace_objects.filter(environment=refused_env).count()
        == 0
    )

    assert result_a["runs"][1]["status"] == RunGroupMemberStatus.QUEUED
    assert result_a["runs"][1]["run_test_id"] is not None
    assert result_a["runs"][1]["test_execution_id"] is not None
    assert dispatched_envs.count(str(refused_env.id)) == 1
    assert dispatched_envs.count(str(healthy_env.id)) == 1

    # Retrying with the same Idempotency-Key returns the exact authoritative outcome.
    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
    ) as replay_dispatch:
        replay = create_run_group(
            organization=organization,
            workspace=workspace,
            user=user,
            idempotency_key="idem-same-payload-refusal-race",
            environment_ids=[refused_env.id, healthy_env.id],
            trials=1,
        )
    assert replay == result_a
    assert replay_dispatch.call_count == 0


@pytest.mark.django_db(transaction=True)
def test_expired_lease_takeover_dispatches_and_fences_stale_owner_refusal(
    user, organization, workspace
):
    target_env = _make_environment(
        organization, workspace, key="fence-refusal-target", name="Target Env"
    )
    sibling_env = _make_environment(
        organization, workspace, key="fence-refusal-sibling", name="Sibling Env"
    )

    worker_a_in_dispatch = threading.Event()
    worker_b_done = threading.Event()
    results: dict[str, object] = {}
    target_dispatches = 0
    target_dispatches_guard = threading.Lock()
    dispatched_envs: list[str] = []

    def dispatch_side_effect(job_id, *args, **kwargs):
        nonlocal target_dispatches
        child = HostedHarnessJob.no_workspace_objects.get(id=job_id)
        with target_dispatches_guard:
            dispatched_envs.append(str(child.environment_id))
            if child.environment_id == target_env.id:
                target_dispatches += 1
                attempt = target_dispatches
            else:
                attempt = 0

        if child.environment_id == target_env.id and attempt == 1:
            worker_a_in_dispatch.set()
            assert worker_b_done.wait(timeout=10)
            # Stale Worker A finally gets a confirmed refusal after Worker B already
            # stole the expired lease and legitimately dispatched child_1.
            raise ConnectionRefusedError("stale temporal connection refused")

    def run_worker_a():
        try:
            results["a"] = create_run_group(
                organization=organization,
                workspace=workspace,
                user=user,
                idempotency_key="idem-lease-expiry-fence-refusal",
                environment_ids=[target_env.id, sibling_env.id],
                trials=1,
            )
        except Exception as exc:
            results["a_error"] = exc
        finally:
            connection.close()

    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow",
        side_effect=dispatch_side_effect,
    ):
        thread_a = threading.Thread(target=run_worker_a)
        thread_a.start()
        assert worker_a_in_dispatch.wait(timeout=10)

        group = SimulationRunGroup.no_workspace_objects.get(
            idempotency_key="idem-lease-expiry-fence-refusal"
        )
        member = SimulationRunGroupMember.no_workspace_objects.get(
            group=group, position=1
        )
        assert member.launch_status == SimulationRunGroupMember.LaunchState.DISPATCHING
        assert member.job_id is not None
        original_child_id = member.job_id

        # Deterministically expire Worker A's lease without any real-time sleep.
        SimulationRunGroupMember.no_workspace_objects.filter(id=member.id).update(
            claim_expires_at=timezone.now() - timedelta(seconds=1)
        )

        # Worker B takes over, actively dispatches target_env's child, and finalizes QUEUED.
        result_b = create_run_group(
            organization=organization,
            workspace=workspace,
            user=user,
            idempotency_key="idem-lease-expiry-fence-refusal",
            environment_ids=[target_env.id, sibling_env.id],
            trials=1,
        )
        worker_b_done.set()
        thread_a.join(timeout=15)
        assert not thread_a.is_alive()

    assert "a_error" not in results, results.get("a_error")
    assert results["a"] == result_b
    assert result_b["runs"][0]["status"] == RunGroupMemberStatus.QUEUED
    assert result_b["runs"][1]["status"] == RunGroupMemberStatus.QUEUED

    # Stale Worker A's refusal was fenced out: child_1 was NOT deleted and remains linked.
    preserved_child = HostedHarnessJob.no_workspace_objects.get(id=original_child_id)
    assert preserved_child.run_group_id == group.id
    assert preserved_child.run_group_position == 1
    assert str(preserved_child.test_execution_id) == str(
        result_b["runs"][0]["test_execution_id"]
    )
    assert dispatched_envs.count(str(target_env.id)) == 2
    assert dispatched_envs.count(str(sibling_env.id)) == 1


@pytest.mark.django_db(transaction=True)
def test_expired_lease_takeover_preserves_child_on_takeover_refusal_after_prior_dispatch(
    user, organization, workspace
):
    from simulate.services import run_groups as run_groups_module
    from simulate.services.harness_submit import sweep_orphaned_queued_runs

    target_env = _make_environment(
        organization, workspace, key="takeover-preserve-target", name="Target Env"
    )
    sibling_env = _make_environment(
        organization, workspace, key="takeover-preserve-sibling", name="Sibling Env"
    )

    worker_a_dispatched = threading.Event()
    worker_b_done = threading.Event()
    results: dict[str, object] = {}
    target_dispatches = 0
    target_dispatches_guard = threading.Lock()
    original_finalize = run_groups_module._finalize_member_queued

    def dispatch_side_effect(job_id, *args, **kwargs):
        nonlocal target_dispatches
        child = HostedHarnessJob.no_workspace_objects.get(id=job_id)
        if child.environment_id != target_env.id:
            return
        with target_dispatches_guard:
            target_dispatches += 1
            attempt = target_dispatches
        if attempt == 1:
            # Worker A's workflow IS accepted by Temporal (before attempt registration).
            return
        # Worker B's takeover dispatch attempt hits a local/network ConnectionRefusedError;
        # this does NOT prove Worker A never started the workflow.
        raise ConnectionRefusedError("worker b failed to connect to temporal")

    def delayed_worker_a_finalize(*, group, position, claim_token, child):
        if position == 1 and child.environment_id == target_env.id:
            if not worker_a_dispatched.is_set():
                worker_a_dispatched.set()
                assert worker_b_done.wait(timeout=10)
        return original_finalize(
            group=group,
            position=position,
            claim_token=claim_token,
            child=child,
        )

    def run_worker_a():
        try:
            results["a"] = create_run_group(
                organization=organization,
                workspace=workspace,
                user=user,
                idempotency_key="idem-takeover-preserve-child",
                environment_ids=[target_env.id, sibling_env.id],
                trials=1,
            )
        except Exception as exc:
            results["a_error"] = exc
        finally:
            connection.close()

    with (
        patch(
            "simulate.services.run_groups.start_hosted_harness_gateway_workflow",
            side_effect=dispatch_side_effect,
        ),
        patch(
            "simulate.services.run_groups._finalize_member_queued",
            side_effect=delayed_worker_a_finalize,
        ),
    ):
        thread_a = threading.Thread(target=run_worker_a)
        thread_a.start()
        assert worker_a_dispatched.wait(timeout=10)

        group = SimulationRunGroup.no_workspace_objects.get(
            idempotency_key="idem-takeover-preserve-child"
        )
        member = SimulationRunGroupMember.no_workspace_objects.get(
            group=group, position=1
        )
        assert member.launch_status == SimulationRunGroupMember.LaunchState.DISPATCHING
        assert member.job_id is not None
        original_child_id = member.job_id
        original_child = HostedHarnessJob.no_workspace_objects.get(id=original_child_id)

        # Deterministically expire Worker A's lease after Temporal accepted its dispatch
        # and before any attempt is registered.
        SimulationRunGroupMember.no_workspace_objects.filter(id=member.id).update(
            claim_expires_at=timezone.now() - timedelta(seconds=1)
        )

        # Worker B takes over, retries dispatch, gets ConnectionRefusedError, and MUST
        # preserve the existing child and its run IDs instead of deleting it.
        result_b = create_run_group(
            organization=organization,
            workspace=workspace,
            user=user,
            idempotency_key="idem-takeover-preserve-child",
            environment_ids=[target_env.id, sibling_env.id],
            trials=1,
        )
        worker_b_done.set()
        thread_a.join(timeout=15)
        assert not thread_a.is_alive()

    assert "a_error" not in results, results.get("a_error")
    assert results["a"] == result_b
    assert result_b["runs"][0]["status"] == RunGroupMemberStatus.QUEUED
    assert result_b["runs"][0]["run_test_id"] == original_child.run_test_id
    assert result_b["runs"][0]["test_execution_id"] == original_child.test_execution_id
    assert result_b["runs"][0]["error"] is None
    assert result_b["runs"][1]["status"] == RunGroupMemberStatus.QUEUED
    assert target_dispatches == 2

    # Child job, TestExecution, and RunGroupMember link all survive intact.
    preserved_child = HostedHarnessJob.no_workspace_objects.get(id=original_child_id)
    assert preserved_child.state == HostedHarnessJob.State.QUEUED
    assert preserved_child.run_group_id == group.id
    assert preserved_child.run_group_position == 1
    assert SimulationTestExecution.no_workspace_objects.filter(
        id=original_child.test_execution_id
    ).exists()
    member.refresh_from_db()
    assert member.launch_status == SimulationRunGroupMember.LaunchState.QUEUED
    assert member.job_id == original_child_id

    detail = get_run_group_detail(
        group_id=group.id,
        organization=organization,
        workspace=workspace,
    )
    assert detail is not None
    assert detail["members"][0]["status"] == LiveRunStatus.QUEUED
    assert detail["members"][0]["run_test_id"] == original_child.run_test_id
    assert detail["members"][0]["test_execution_id"] == original_child.test_execution_id
    assert detail["members"][0]["error"] is None

    # Replay returns the exact same group without re-dispatching.
    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
    ) as replay_dispatch:
        replay = create_run_group(
            organization=organization,
            workspace=workspace,
            user=user,
            idempotency_key="idem-takeover-preserve-child",
            environment_ids=[target_env.id, sibling_env.id],
            trials=1,
        )
    assert replay == result_b
    assert replay_dispatch.call_count == 0

    # If the earlier dispatch never actually reached Temporal, LV-B7's orphan sweeper
    # reconciles and re-dispatches the preserved queued child after the grace period.
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as sweeper_dispatch,
    ):
        swept = sweep_orphaned_queued_runs(now=timezone.now() + timedelta(minutes=3))
    assert swept["dispatched"] >= 1
    dispatched_job_ids = {call.args[0] for call in sweeper_dispatch.call_args_list}
    assert str(original_child_id) in dispatched_job_ids


def test_own_expired_lease_fails_closed_without_deleting_child_when_no_takeover_occurred(
    user, organization, workspace
):
    target_env = _make_environment(
        organization, workspace, key="self-expiry-target", name="Self Expiry Env"
    )

    def expire_lease_then_refuse(job_id, *args, **kwargs):
        member = SimulationRunGroupMember.no_workspace_objects.get(job_id=job_id)
        SimulationRunGroupMember.no_workspace_objects.filter(id=member.id).update(
            claim_expires_at=timezone.now() - timedelta(seconds=1)
        )
        raise ConnectionRefusedError("late refusal after own lease expired")

    with (
        patch(
            "simulate.services.run_groups.start_hosted_harness_gateway_workflow",
            side_effect=expire_lease_then_refuse,
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        create_run_group(
            organization=organization,
            workspace=workspace,
            user=user,
            idempotency_key="idem-own-lease-expired",
            environment_ids=[target_env.id],
            trials=1,
        )

    assert exc_info.value.code == "run_group_in_progress"
    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.retryable is True

    # Because the owner's own lease had expired, it did NOT delete child_1 or mark FAILED.
    child = HostedHarnessJob.no_workspace_objects.get(environment=target_env)
    member = SimulationRunGroupMember.no_workspace_objects.get(job_id=child.id)
    assert member.launch_status == SimulationRunGroupMember.LaunchState.DISPATCHING

    # Replay acquires a fresh lease, dispatches child_1 cleanly, and preserves its identity.
    with patch(
        "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
    ) as retry_dispatch:
        recovered = create_run_group(
            organization=organization,
            workspace=workspace,
            user=user,
            idempotency_key="idem-own-lease-expired",
            environment_ids=[target_env.id],
            trials=1,
        )

    assert retry_dispatch.call_count == 1
    assert recovered["runs"][0]["status"] == RunGroupMemberStatus.QUEUED
    assert recovered["runs"][0]["test_execution_id"] == child.test_execution_id


def test_crash_after_dispatch_recovers_existing_child_even_after_readiness_and_quota_flip(
    auth_client, organization, workspace
):
    first_env = _make_environment(
        organization, workspace, key="crash-env-1", name="Crash Env 1"
    )
    second_env = _make_environment(
        organization, workspace, key="crash-env-2", name="Crash Env 2"
    )
    body = {"environment_ids": [str(first_env.id), str(second_env.id)], "trials": 1}

    from simulate.services import run_groups as run_groups_module

    original_finalize = run_groups_module._finalize_member_queued

    def crash_before_second_finalize(*, group, position, claim_token, child):
        if position == 2:
            raise RuntimeError("simulated worker crash before member finalize")
        return original_finalize(
            group=group,
            position=position,
            claim_token=claim_token,
            child=child,
        )

    with (
        patch(
            "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
        ) as start_workflow,
        patch(
            "simulate.services.run_groups._finalize_member_queued",
            side_effect=crash_before_second_finalize,
        ),
        pytest.raises(RuntimeError, match="simulated worker crash"),
    ):
        auth_client.post(
            RUN_GROUPS_URL,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-crash-after-dispatch",
        )

    assert start_workflow.call_count == 2
    group = SimulationRunGroup.no_workspace_objects.get(
        idempotency_key="idem-crash-after-dispatch"
    )
    second_member = SimulationRunGroupMember.no_workspace_objects.get(
        group=group, position=2
    )
    assert (
        second_member.launch_status == SimulationRunGroupMember.LaunchState.DISPATCHING
    )
    original_second_child = HostedHarnessJob.no_workspace_objects.get(
        environment=second_env
    )
    assert second_member.job_id == original_second_child.id

    # Deterministically expire the crashed worker's lease so replay can take over.
    SimulationRunGroupMember.no_workspace_objects.filter(id=second_member.id).update(
        claim_expires_at=timezone.now() - timedelta(seconds=1)
    )

    # Flip mutable prerequisites before replay: second_env becomes unready AND quota refuses.
    second_env.state = HostedHarnessJob.State.PROVISIONING
    second_env.save(update_fields=["state", "updated_at"])

    # Temporal workflow ID already exists from the pre-crash dispatch.
    with (
        patch(
            "simulate.services.run_groups.start_hosted_harness_gateway_workflow",
            side_effect=WorkflowAlreadyStartedError(
                workflow_id=f"hosted-harness-gateway-{original_second_child.id}",
                workflow_type="HostedHarnessGatewayWorkflow",
            ),
        ) as replay_workflow,
        patch(
            "simulate.services.run_groups.require_harness_call_usage",
            side_effect=HostedHarnessError(
                "usage_limit", "organization usage limit reached", status_code=402
            ),
        ) as usage_check,
    ):
        replay = auth_client.post(
            RUN_GROUPS_URL,
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-crash-after-dispatch",
        )

    assert replay.status_code == status.HTTP_202_ACCEPTED
    payload = replay.json()
    assert payload["group_id"] == str(group.id)
    assert payload["runs"][1]["status"] == RunGroupMemberStatus.QUEUED
    assert payload["runs"][1]["run_test_id"] == str(original_second_child.run_test_id)
    assert payload["runs"][1]["test_execution_id"] == str(
        original_second_child.test_execution_id
    )
    assert payload["runs"][1]["error"] is None
    assert replay_workflow.call_count == 1
    assert usage_check.call_count == 0

    original_second_child.refresh_from_db()
    assert original_second_child.run_group_id == group.id
    assert original_second_child.run_group_position == 2

    detail = auth_client.get(f"{RUN_GROUPS_URL}{group.id}/").json()
    assert detail["members"][1]["test_execution_id"] == str(
        original_second_child.test_execution_id
    )
    assert detail["members"][1]["status"] == LiveRunStatus.QUEUED
    assert detail["members"][1]["error"] is None


@pytest.mark.django_db(transaction=True)
def test_stale_owner_losing_fence_before_commit_never_leaves_sweepable_orphan(
    user, organization, workspace
):
    from simulate.services import run_groups as run_groups_module
    from simulate.services.harness_submit import sweep_orphaned_queued_runs

    target_env = _make_environment(
        organization, workspace, key="pre-dispatch-fence-env", name="Pre Dispatch Env"
    )

    worker_a_paused_before_create = threading.Event()
    worker_b_done = threading.Event()
    results: dict[str, object] = {}

    original_create = run_groups_module.create_selected_harness_run
    create_calls = 0
    create_guard = threading.Lock()

    def slow_create_selected_harness_run(*args, **kwargs):
        nonlocal create_calls
        with create_guard:
            create_calls += 1
            call_number = create_calls
        if call_number == 1:
            worker_a_paused_before_create.set()
            assert worker_b_done.wait(timeout=10)
            return original_create(*args, **kwargs)
        raise HostedHarnessError(
            "usage_limit",
            "organization usage limit reached",
            status_code=402,
        )

    def run_worker_a():
        try:
            results["a"] = create_run_group(
                organization=organization,
                workspace=workspace,
                user=user,
                idempotency_key="idem-pre-dispatch-fence",
                environment_ids=[target_env.id],
                trials=1,
            )
        except Exception as exc:
            results["a_error"] = exc
        finally:
            connection.close()

    with (
        patch(
            "simulate.services.run_groups.create_selected_harness_run",
            side_effect=slow_create_selected_harness_run,
        ),
        patch(
            "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
        ) as start_workflow,
    ):
        thread_a = threading.Thread(target=run_worker_a)
        thread_a.start()
        assert worker_a_paused_before_create.wait(timeout=10)

        group = SimulationRunGroup.no_workspace_objects.get(
            idempotency_key="idem-pre-dispatch-fence"
        )
        member = SimulationRunGroupMember.no_workspace_objects.get(
            group=group, position=1
        )
        # Expire Worker A's lease well past the 90s claim TTL before Worker B finalizes FAILED.
        SimulationRunGroupMember.no_workspace_objects.filter(id=member.id).update(
            claim_expires_at=timezone.now() - timedelta(minutes=5)
        )

        # Worker B steals the expired lease and finalizes FAILED (usage_limit).
        result_b = create_run_group(
            organization=organization,
            workspace=workspace,
            user=user,
            idempotency_key="idem-pre-dispatch-fence",
            environment_ids=[target_env.id],
            trials=1,
        )
        worker_b_done.set()
        thread_a.join(timeout=15)
        assert not thread_a.is_alive()

    assert "a_error" not in results, results.get("a_error")
    assert results["a"] == result_b
    assert result_b["runs"][0]["status"] == RunGroupMemberStatus.FAILED
    assert result_b["runs"][0]["error"]["code"] == "usage_limit"
    assert start_workflow.call_count == 0
    assert (
        HostedHarnessJob.no_workspace_objects.filter(environment=target_env).count()
        == 0
    )

    # Running LV-B7's orphan sweeper well past the 2m grace period must find and dispatch
    # zero hidden children behind the failed member.
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as sweeper_dispatch,
    ):
        swept = sweep_orphaned_queued_runs(now=timezone.now() + timedelta(minutes=5))
    assert swept["dispatched"] == 0
    assert sweeper_dispatch.call_count == 0

    detail = get_run_group_detail(
        group_id=group.id,
        organization=organization,
        workspace=workspace,
    )
    assert detail is not None
    assert detail["members"][0]["status"] == LiveRunStatus.FAILED
    assert detail["members"][0]["run_test_id"] is None
    assert detail["members"][0]["test_execution_id"] is None


@pytest.mark.django_db(transaction=True)
def test_lease_expiry_mid_create_transaction_rolls_back_child_atomically(
    user, organization, workspace
):
    from simulate.services import run_groups as run_groups_module
    from simulate.services.harness_submit import sweep_orphaned_queued_runs

    target_env = _make_environment(
        organization, workspace, key="mid-tx-expiry-env", name="Mid Tx Expiry Env"
    )
    original_create = run_groups_module.create_selected_harness_run

    def expire_before_on_child_created(*args, **kwargs):
        original_on_child_created = kwargs["on_child_created"]

        def expiring_on_child_created(child):
            # Simulate a >90s stall inside create_selected_harness_run's DB transaction
            # after before_create_lock passed and right before commit.
            member = SimulationRunGroupMember.no_workspace_objects.get(
                group__idempotency_key="idem-mid-tx-expiry",
                position=1,
            )
            with patch(
                "simulate.services.run_groups.timezone.now",
                return_value=member.claim_expires_at + timedelta(seconds=1),
            ):
                return original_on_child_created(child)

        kwargs["on_child_created"] = expiring_on_child_created
        return original_create(*args, **kwargs)

    with (
        patch(
            "simulate.services.run_groups.create_selected_harness_run",
            side_effect=expire_before_on_child_created,
        ),
        patch(
            "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
        ) as start_workflow,
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        create_run_group(
            organization=organization,
            workspace=workspace,
            user=user,
            idempotency_key="idem-mid-tx-expiry",
            environment_ids=[target_env.id],
            trials=1,
        )

    assert exc_info.value.code == "run_group_in_progress"
    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert start_workflow.call_count == 0
    # Entire child creation transaction rolled back cleanly: zero orphan rows in DB.
    assert (
        HostedHarnessJob.no_workspace_objects.filter(environment=target_env).count()
        == 0
    )
    assert (
        SimulationTestExecution.no_workspace_objects.filter(
            run_test=target_env.run_test
        ).count()
        == 0
    )

    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as sweeper_dispatch,
    ):
        swept = sweep_orphaned_queued_runs(now=timezone.now() + timedelta(minutes=5))
    assert swept["dispatched"] == 0
    assert sweeper_dispatch.call_count == 0


def test_live_snapshot_populates_group_ref_for_group_members_and_none_for_standalone(
    auth_client, organization, workspace
):
    from simulate.services.hosted_harness import create_selected_harness_run

    env_a = _make_environment(
        organization, workspace, key="live-grp-env-a", name="Support staging"
    )
    env_b = _make_environment(
        organization, workspace, key="live-grp-env-b", name="Support prod"
    )
    standalone_env = _make_environment(
        organization, workspace, key="live-grp-env-solo", name="Standalone env"
    )

    with patch("simulate.services.run_groups.start_hosted_harness_gateway_workflow"):
        create_resp = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(env_a.id), str(env_b.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-live-snapshot-group",
        )
    assert create_resp.status_code == status.HTTP_202_ACCEPTED
    created = create_resp.json()
    group_id = created["group_id"]
    member_one_execution_id = created["runs"][0]["test_execution_id"]
    member_two_execution_id = created["runs"][1]["test_execution_id"]

    standalone_job, _ = create_selected_harness_run(
        standalone_env,
        scenario_keys=["scenario-a"],
        trials=1,
        idempotency_key="idem-live-snapshot-standalone",
    )
    standalone_execution_id = str(standalone_job.test_execution_id)

    for execution_id, expected_position in (
        (member_one_execution_id, 1),
        (member_two_execution_id, 2),
    ):
        resp = auth_client.get(f"/simulate/v3/test-executions/{execution_id}/live/")
        assert resp.status_code == status.HTTP_200_OK
        payload = resp.json()
        serializer = LiveRunSnapshotSerializer(data=payload)
        assert serializer.is_valid(), serializer.errors
        assert payload["run"]["group"] == {
            "id": group_id,
            "member_count": 2,
            "position": expected_position,
        }

    solo_resp = auth_client.get(
        f"/simulate/v3/test-executions/{standalone_execution_id}/live/"
    )
    assert solo_resp.status_code == status.HTTP_200_OK
    solo_payload = solo_resp.json()
    solo_serializer = LiveRunSnapshotSerializer(data=solo_payload)
    assert solo_serializer.is_valid(), solo_serializer.errors
    assert solo_payload["run"]["group"] is None

    # Verify O(1) query parity: group member snapshot runs zero extra queries vs standalone.
    scoped_member = scoped_live_execution(
        test_execution_id=member_one_execution_id,
        organization=organization,
        workspace=workspace,
    )
    scoped_solo = scoped_live_execution(
        test_execution_id=standalone_execution_id,
        organization=organization,
        workspace=workspace,
    )
    assert scoped_member is not None and scoped_solo is not None
    with CaptureQueriesContext(connection) as member_queries:
        member_snapshot = build_live_run_snapshot(scoped_member)
    with CaptureQueriesContext(connection) as solo_queries:
        solo_snapshot = build_live_run_snapshot(scoped_solo)
    assert member_snapshot["run"]["group"] == {
        "id": group_id,
        "member_count": 2,
        "position": 1,
    }
    assert solo_snapshot["run"]["group"] is None
    assert len(member_queries) == len(solo_queries)


def test_live_snapshot_returns_none_for_soft_deleted_or_cross_org_run_group(
    auth_client, organization, workspace
):
    env_a = _make_environment(
        organization, workspace, key="live-grp-del-env", name="Support deleted"
    )
    with patch("simulate.services.run_groups.start_hosted_harness_gateway_workflow"):
        create_resp = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(env_a.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-live-snapshot-deleted-group",
        )
    assert create_resp.status_code == status.HTTP_202_ACCEPTED
    group_id = create_resp.json()["group_id"]
    execution_id = create_resp.json()["runs"][0]["test_execution_id"]

    # Soft-deleted group must not surface in live snapshot.
    SimulationRunGroup.no_workspace_objects.filter(id=group_id).update(deleted=True)
    scoped_deleted = scoped_live_execution(
        test_execution_id=execution_id,
        organization=organization,
        workspace=workspace,
    )
    assert scoped_deleted is not None
    assert build_live_run_snapshot(scoped_deleted)["run"]["group"] is None

    # Cross-org group mismatch must also return None.
    other_org = Organization.objects.create(
        name="Other Group Org", display_name="Other Group Org"
    )
    SimulationRunGroup.no_workspace_objects.filter(id=group_id).update(
        deleted=False, organization=other_org
    )
    scoped_cross_org = scoped_live_execution(
        test_execution_id=execution_id,
        organization=organization,
        workspace=workspace,
    )
    assert scoped_cross_org is not None
    assert build_live_run_snapshot(scoped_cross_org)["run"]["group"] is None


def test_run_group_enforces_workspace_max_run_credits_policy_and_refuses_paused_telephony(
    auth_client, organization, workspace
):
    """Run-group members enforce apply_policy=True (workspace ceiling) and _refuse_paused_run."""
    from simulate.models import SimulationRunPolicy

    env_policy = _make_environment(
        organization, workspace, key="f1-policy-env", name="Policy Env"
    )
    SimulationRunPolicy.no_workspace_objects.update_or_create(
        organization=organization,
        workspace=workspace,
        defaults={"max_run_credits": 250},
    )

    from decimal import Decimal

    with (
        patch(
            "simulate.services.harness_usage.is_cloud_billing_active",
            return_value=True,
        ),
        patch(
            "simulate.services.harness_usage.dimension_unit_usd",
            return_value=Decimal("0.01"),
        ),
        patch("simulate.services.run_groups.start_hosted_harness_gateway_workflow"),
    ):
        resp = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(env_policy.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-f1-workspace-policy",
        )
    assert resp.status_code == status.HTTP_202_ACCEPTED, resp.content
    member_payload = resp.json()["runs"][0]
    assert member_payload["status"] == RunGroupMemberStatus.QUEUED.value, member_payload
    child_exec_id = member_payload["test_execution_id"]
    assert child_exec_id is not None
    child_job = HostedHarnessJob.no_workspace_objects.get(
        test_execution_id=child_exec_id
    )
    assert child_job.environment_id == env_policy.id
    assert child_job.max_credits == 250

    env_paused = _make_environment(
        organization, workspace, key="f1-paused-env", name="Paused Env"
    )
    with (
        patch(
            "simulate.services.harness_provider._refuse_paused_run",
            side_effect=HostedHarnessError(
                "telephony_paused",
                "Voice calling is paused for this environment.",
                status_code=409,
            ),
        ),
        patch(
            "simulate.services.run_groups.start_hosted_harness_gateway_workflow"
        ) as mock_dispatch,
    ):
        paused_resp = auth_client.post(
            RUN_GROUPS_URL,
            {"environment_ids": [str(env_paused.id)], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="idem-f1-paused-telephony",
        )
    assert paused_resp.status_code == status.HTTP_202_ACCEPTED, paused_resp.content
    paused_member = paused_resp.json()["runs"][0]
    assert paused_member["test_execution_id"] is None
    assert paused_member["status"] == "failed"
    assert paused_member["error"]["code"] == "telephony_paused"
    mock_dispatch.assert_not_called()


def test_classify_receipt_evidence_unmeasured_is_done_not_scored() -> None:
    from simulate.services.run_groups import _classify_receipt

    for domain in ("artifact", "simulator"):
        assert _classify_receipt(
            "errored",
            {
                "call": {"duration_seconds": 15},
                "failure": {"domain": domain, "code": "evidence_unmeasured"},
            },
        ) == ("done", "not_scored")
