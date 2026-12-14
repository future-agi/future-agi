"""Error Feed claim paths stay on the primary database and never hit the replica."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from simulate.models import Scenarios
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from tfc.routers import ReadReplicaRouter, _is_force_primary
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationAttempt,
    TraceInvestigationAttemptStatus,
    TraceInvestigationJob,
    TraceInvestigationJobState,
)
from tracer.models.trace_scan import TraceScanConfig
from tracer.services.trace_investigation import claim_due_investigations

pytestmark = pytest.mark.django_db(transaction=True)

CLAIM_URL = "/tracer/internal/error-feed-v2/claims/"


def _configure_observe_scan(project):
    return TraceScanConfig.no_workspace_objects.using("default").create(
        project=project,
        sampling_rate=1.0,
        enabled=True,
        scan_version="omega-v1",
        omega_memory=[],
        omega_limits={"max_model_calls": 4},
    )


def _create_observe_job(project, *, now, state=TraceInvestigationJobState.WAITING):
    return TraceInvestigationJob.no_workspace_objects.using("default").create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        trace_id=uuid.uuid4(),
        root_span_id="0123456789abcdef",
        root_end_time=now - timedelta(minutes=1),
        state=state,
        not_before=now - timedelta(seconds=1),
    )


def _create_expired_attempt(job, *, now):
    return TraceInvestigationAttempt.no_workspace_objects.using("default").create(
        job=job,
        generation=job.generation,
        worker_id="stale-worker",
        engine_version="omega-v1",
        status=TraceInvestigationAttemptStatus.CLAIMED,
        lease_token_digest="a" * 64,
        lease_expires_at=now - timedelta(seconds=10),
        read_cutoff=now - timedelta(minutes=2),
        memory_snapshot_id="snapshot-1",
        memory_digest=f"sha256:{'0' * 64}",
        memory=[],
        limits={"max_model_calls": 4},
    )


def _create_simulation_job(project, execution, call, *, now, not_before=None):
    return TraceInvestigationJob.no_workspace_objects.using("default").create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
        test_execution=execution,
        call_execution=call,
        state=TraceInvestigationJobState.WAITING,
        not_before=not_before or (now - timedelta(seconds=1)),
    )


def _create_simulation_calls(organization, workspace, count=1):
    scenario = Scenarios.objects.using("default").create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    run = RunTest.objects.using("default").create(
        name="claim-primary-sim",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.using("default").create(
        run_test=run,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )
    calls = [
        CallExecution.objects.using("default").create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            call_summary=f"failed call {index}",
        )
        for index in range(count)
    ]
    return execution, calls


class _ReplicaWriteRouter(ReadReplicaRouter):
    """Router that directs unpinned writes and locking reads to the replica."""

    def db_for_write(self, model, **hints):
        return "replica"


def test_claim_view_runs_under_force_primary(client, settings, monkeypatch):
    settings.INTERNAL_API_SECRET = "test-secret"
    seen: list[bool] = []

    def fake_claim(**kwargs):
        seen.append(_is_force_primary())
        return {"claims": []}

    monkeypatch.setattr(
        "tracer.views.trace_investigation.claim_due_investigations",
        fake_claim,
    )
    response = client.post(
        CLAIM_URL,
        {"worker_id": "node-1", "engine_version": "omega-v1", "limit": 1},
        content_type="application/json",
        HTTP_AUTHORIZATION="Bearer test-secret",
    )
    assert response.status_code == 200
    assert seen == [True]


def test_claim_endpoint_observe_uses_primary_and_never_touches_replica(
    lagging_replica,  # noqa: F811
    client,
    observe_project,
    settings,
):
    settings.INTERNAL_API_SECRET = "test-secret"
    settings.ERROR_FEED_OMEGA_DELAY_SECONDS = 0
    settings.ERROR_FEED_OMEGA_PROJECT_CONCURRENCY = 1
    settings.READ_REPLICA_OPT_IN = ["ALL_MODELS_USE_READ_REPLICA"]

    now = timezone.now()
    lagging_replica.freeze()

    _configure_observe_scan(observe_project)
    due_job = _create_observe_job(observe_project, now=now)
    expired_job = _create_observe_job(
        observe_project,
        now=now,
        state=TraceInvestigationJobState.RUNNING,
    )
    expired_attempt = _create_expired_attempt(expired_job, now=now)

    with lagging_replica.capture() as replica_queries:
        response = client.post(
            CLAIM_URL,
            {"worker_id": "node-1", "engine_version": "omega-v1", "limit": 2},
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer test-secret",
        )

    assert response.status_code == 200, response.content
    assert replica_queries.captured_queries == []
    claims = response.json()["claims"]
    assert len(claims) == 1
    assert claims[0]["job_id"] == str(due_job.id)

    expired_attempt.refresh_from_db(using="default")
    expired_job.refresh_from_db(using="default")
    assert expired_attempt.status == TraceInvestigationAttemptStatus.EXPIRED
    assert expired_job.state == TraceInvestigationJobState.WAITING
    assert expired_job.generation == 2

    # A second due job must still observe the active claim on the primary
    # even while the replica snapshot sees zero active attempts.
    _create_observe_job(observe_project, now=now)
    with lagging_replica.capture() as second_replica_queries:
        second_response = client.post(
            CLAIM_URL,
            {"worker_id": "node-2", "engine_version": "omega-v1", "limit": 2},
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer test-secret",
        )

    assert second_response.status_code == 200, second_response.content
    assert second_replica_queries.captured_queries == []
    assert second_response.json()["claims"] == []


def test_claim_simulation_uses_primary_and_never_touches_replica(
    lagging_replica,  # noqa: F811
    project,
    organization,
    workspace,
    settings,
):
    settings.ERROR_FEED_OMEGA_SIMULATION_CONCURRENCY = 1
    settings.READ_REPLICA_OPT_IN = ["ALL_MODELS_USE_READ_REPLICA"]

    now = timezone.now()
    execution, (first_call, second_call) = _create_simulation_calls(
        organization, workspace, count=2
    )
    lagging_replica.freeze()

    first_job = _create_simulation_job(
        project,
        execution,
        first_call,
        now=now,
        not_before=now - timedelta(seconds=2),
    )
    _create_simulation_job(project, execution, second_call, now=now)

    with lagging_replica.capture() as replica_queries:
        first_result = claim_due_investigations(
            worker_id="node-1",
            engine_version="omega-v1",
            limit=2,
        )

    assert replica_queries.captured_queries == []
    claims = first_result["claims"]
    assert len(claims) == 1
    claim = claims[0]
    assert claim["job_id"] == first_job.id
    assert claim["workload_type"] == InvestigationWorkload.SIMULATION_TEST_EXECUTION
    assert claim["test_execution_id"] == execution.id

    with lagging_replica.capture() as second_replica_queries:
        second_result = claim_due_investigations(
            worker_id="node-2",
            engine_version="omega-v1",
            limit=2,
        )

    assert second_replica_queries.captured_queries == []
    assert second_result["claims"] == []


def test_claim_locks_bypass_read_only_replica_router(
    lagging_replica,  # noqa: F811
    project,
    observe_project,
    organization,
    workspace,
    settings,
):
    settings.ERROR_FEED_OMEGA_DELAY_SECONDS = 0
    settings.ERROR_FEED_OMEGA_PROJECT_CONCURRENCY = 1
    settings.ERROR_FEED_OMEGA_SIMULATION_CONCURRENCY = 1
    settings.READ_REPLICA_OPT_IN = ["ALL_MODELS_USE_READ_REPLICA"]

    now = timezone.now()
    _configure_observe_scan(observe_project)
    observe_job = _create_observe_job(observe_project, now=now)
    expired_job = _create_observe_job(
        observe_project,
        now=now,
        state=TraceInvestigationJobState.RUNNING,
    )
    expired_attempt = _create_expired_attempt(expired_job, now=now)

    execution, (sim_call,) = _create_simulation_calls(organization, workspace)
    sim_job = _create_simulation_job(project, execution, sim_call, now=now)

    with (
        override_settings(DATABASE_ROUTERS=[_ReplicaWriteRouter()]),
        transaction.atomic(using=lagging_replica.alias),
    ):
        with lagging_replica.connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
        with lagging_replica.capture() as replica_queries:
            result = claim_due_investigations(
                worker_id="node-1",
                engine_version="omega-v1",
                limit=2,
            )

    assert replica_queries.captured_queries == []
    claimed_ids = {claim["job_id"] for claim in result["claims"]}
    assert claimed_ids == {sim_job.id, observe_job.id}

    expired_attempt.refresh_from_db(using="default")
    assert expired_attempt.status == TraceInvestigationAttemptStatus.EXPIRED
