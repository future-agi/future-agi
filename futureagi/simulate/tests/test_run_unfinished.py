"""Batched unfinished-call summaries for the Runs table (`unfinished_summaries` and
`GET /simulate/run-tests/{id}/executions/`)."""

from __future__ import annotations

import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    RunTest,
    TestExecution,
)
from simulate.selectors.run_resume import (
    TERMINAL_JOB_STATES,
    UnfinishedReason,
    UnfinishedReasonCount,
    UnfinishedSummary,
    resume_state,
    status_reasons,
    unfinished_and_status_reasons,
    unfinished_executions,
    unfinished_summaries,
)
from simulate.services.hosted_harness import (
    create_selected_harness_run,
    register_attempt,
)
from simulate.tests.test_rerun_calls_in_run import (  # noqa: F401
    BASE_URL,
    _finish,
    calls,
    finished_run,
    workflow,
)
from simulate.tests.test_run_resume import CALL, _failure, _result


def _set_state(
    job: HostedHarnessJob,
    *,
    job_state: str,
    run_status: str,
    cancel_reason: str | None = None,
    failure: object = None,
    payload_metadata: dict | None = None,
    attempt_terminal_reason: str | None = None,
) -> TestExecution:
    payload = dict(job.payload or {})
    if payload_metadata is not None:
        payload["metadata"] = payload_metadata
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=job_state,
        current_stage=job_state,
        cancel_reason=cancel_reason,
        failure=failure,
        payload=payload,
    )
    if attempt_terminal_reason is not None:
        HostedHarnessAttempt.no_workspace_objects.filter(
            job=job, attempt_number=job.current_attempt_number
        ).update(terminal_reason=attempt_terminal_reason)
    execution_id = job.test_execution_id
    assert execution_id is not None
    TestExecution.no_workspace_objects.filter(id=execution_id).update(status=run_status)
    job.refresh_from_db()
    return TestExecution.no_workspace_objects.get(id=execution_id)


def _create_sibling_run(
    environment: HostedHarnessJob,
    *,
    scenario_keys: list[str] | None = None,
    trials: int = 1,
    job_state: str = HostedHarnessJob.State.CANCELED,
    run_status: str = TestExecution.ExecutionStatus.CANCELLED,
    cancel_reason: str | None = "user_canceled",
) -> tuple[HostedHarnessJob, TestExecution, list[CallExecution]]:
    run_job, _ = create_selected_harness_run(
        environment,
        scenario_keys=scenario_keys or ["scenario-a", "scenario-b"],
        trials=trials,
        idempotency_key=f"run-{uuid.uuid4().hex}",
    )
    attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
    run_calls = list(
        CallExecution.no_workspace_objects.filter(
            test_execution_id=run_job.test_execution_id
        ).order_by("call_metadata__harness_scenario_key", "id")
    )
    for call in run_calls:
        call.status = CallExecution.CallStatus.COMPLETED
        call.completed_at = timezone.now()
        call.call_metadata = {**(call.call_metadata or {}), "eval_completed": True}
        call.save(update_fields=["status", "completed_at", "call_metadata"])
    _finish(attempt, "completed", f"sandbox-{uuid.uuid4().hex[:8]}")
    execution = _set_state(
        run_job,
        job_state=job_state,
        run_status=run_status,
        cancel_reason=cancel_reason,
    )
    return run_job, execution, run_calls


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "body", "expected_reason"),
    [
        # A1: failure.code == "user_canceled" beats platform_sync domain.
        (
            "errored",
            {"call": CALL, "failure": _failure("platform_sync", "user_canceled")},
            UnfinishedReason.STOPPED,
        ),
        # A2: failure.code == "usage_exhausted" beats platform_sync domain.
        (
            "errored",
            {"call": None, "failure": _failure("platform_sync", "usage_exhausted")},
            UnfinishedReason.USAGE_LIMIT,
        ),
        # A3: platform failure domains (all other codes).
        (
            "errored",
            {"call": CALL, "failure": _failure("platform_sync", "result_not_received")},
            UnfinishedReason.PLATFORM_ERROR,
        ),
        (
            "errored",
            {"call": CALL, "failure": _failure("infrastructure", "call_failed")},
            UnfinishedReason.PLATFORM_ERROR,
        ),
        (
            "errored",
            {"call": CALL, "failure": _failure("connectivity", "timeout")},
            UnfinishedReason.PLATFORM_ERROR,
        ),
        (
            "errored",
            {"call": None, "failure": _failure("platform_sync", "usage_check_failed")},
            UnfinishedReason.PLATFORM_ERROR,
        ),
        # A4: call is None with non-platform domain -> could_not_start.
        (
            "errored",
            {"call": None, "failure": _failure("agent", "target_agent_failed")},
            UnfinishedReason.COULD_NOT_START,
        ),
        (
            "errored",
            {"call": None, "failure": _failure("environment", "world_unavailable")},
            UnfinishedReason.COULD_NOT_START,
        ),
        (
            "errored",
            {"call": None, "failure": _failure("simulator", "setup_crashed")},
            UnfinishedReason.COULD_NOT_START,
        ),
        (
            "errored",
            {"call": None, "failure": _failure("grading", "grader_init_failed")},
            UnfinishedReason.COULD_NOT_START,
        ),
        (
            "errored",
            {"call": None, "failure": _failure("artifact", "upload_init_failed")},
            UnfinishedReason.COULD_NOT_START,
        ),
        # A5: non-skipped receipt matching no A row falls through to B (job cancel_reason=user_canceled -> stopped).
        (
            "errored",
            {"call": None, "failure": None},
            UnfinishedReason.STOPPED,
        ),
        (
            "errored",
            {"call": None, "failure": _failure("future_domain", "unknown_code")},
            UnfinishedReason.STOPPED,
        ),
    ],
    ids=[
        "A1-user-canceled",
        "A2-usage-exhausted",
        "A3-result-not-received",
        "A3-infrastructure-call-failed",
        "A3-connectivity-timeout",
        "A3-usage-check-failed",
        "A4-agent-no-call",
        "A4-environment-no-call",
        "A4-simulator-no-call",
        "A4-grading-no-call",
        "A4-artifact-no-call",
        "A5-null-failure-fallthrough",
        "A5-unknown-domain-fallthrough",
    ],
)
def test_rule_a_receipt_reasons_and_parity(
    finished_run,  # noqa: F811
    calls,  # noqa: F811
    status,
    body,
    expected_reason,
):
    first, second = calls
    _result(finished_run, first, status="passed")
    _result(finished_run, second, status=status, body=body)
    execution = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.CANCELED,
        run_status=TestExecution.ExecutionStatus.CANCELLED,
        cancel_reason="user_canceled",
    )

    summary = unfinished_summaries([execution])[execution.id]

    assert summary == UnfinishedSummary(
        count=1,
        total=2,
        reasons=(UnfinishedReasonCount(reason=expected_reason, count=1),),
        resumable=True,
    )
    assert summary.count == len(unfinished_executions(finished_run))
    state = resume_state(execution)
    assert summary.resumable == state.resumable
    assert summary.count == state.unfinished


@pytest.mark.django_db
@pytest.mark.parametrize(
    "with_skipped_receipt", [False, True], ids=["no-receipt", "skipped"]
)
@pytest.mark.parametrize(
    (
        "job_state",
        "run_status",
        "cancel_reason",
        "failure",
        "payload_metadata",
        "attempt_reason",
        "expected_reason",
    ),
    [
        # B1: job.cancel_reason or attempt.terminal_reason == user_canceled.
        (
            HostedHarnessJob.State.CANCELED,
            TestExecution.ExecutionStatus.CANCELLED,
            "user_canceled",
            None,
            None,
            None,
            UnfinishedReason.STOPPED,
        ),
        (
            HostedHarnessJob.State.CANCELED,
            TestExecution.ExecutionStatus.CANCELLED,
            None,
            None,
            None,
            "user_canceled",
            UnfinishedReason.STOPPED,
        ),
        # B2: job.cancel_reason or attempt.terminal_reason == ttl_exceeded.
        (
            HostedHarnessJob.State.CANCELED,
            TestExecution.ExecutionStatus.CANCELLED,
            "ttl_exceeded",
            None,
            None,
            None,
            UnfinishedReason.TIMED_OUT,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            None,
            None,
            "ttl_exceeded",
            UnfinishedReason.TIMED_OUT,
        ),
        # B3: payload.metadata.usage_limit.allowed is False (JSON bool -> KeyTextTransform "false") or failure.code.
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            None,
            {"usage_limit": {"allowed": False, "reason": "limit"}},
            None,
            UnfinishedReason.USAGE_LIMIT,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            _failure("platform_sync", "usage_limit"),
            None,
            None,
            UnfinishedReason.USAGE_LIMIT,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            _failure("platform_sync", "usage_exhausted"),
            None,
            None,
            UnfinishedReason.USAGE_LIMIT,
        ),
        # B4: job.failure.domain in PLATFORM_FAILURE_DOMAINS or attempt.terminal_reason == terminal_event_lost.
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            _failure("infrastructure", "sandbox_lost"),
            None,
            None,
            UnfinishedReason.PLATFORM_ERROR,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            None,
            None,
            "terminal_event_lost",
            UnfinishedReason.PLATFORM_ERROR,
        ),
        # B5: job.state == COMPLETED -> not_started (resumable=True).
        (
            HostedHarnessJob.State.COMPLETED,
            TestExecution.ExecutionStatus.COMPLETED,
            None,
            None,
            None,
            None,
            UnfinishedReason.NOT_STARTED,
        ),
        # B6: job.state == FAILED and failure.domain in {agent, environment, simulator} -> could_not_start.
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            _failure("agent", "agent_crash"),
            None,
            None,
            UnfinishedReason.COULD_NOT_START,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            _failure("environment", "world_boot_failed"),
            None,
            None,
            UnfinishedReason.COULD_NOT_START,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            _failure("simulator", "sim_boot_failed"),
            None,
            None,
            UnfinishedReason.COULD_NOT_START,
        ),
        # B7: anything else -> other.
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            None,
            None,
            None,
            UnfinishedReason.OTHER,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            _failure("grading", "grader_error"),
            None,
            None,
            UnfinishedReason.OTHER,
        ),
        (
            HostedHarnessJob.State.CANCELED,
            TestExecution.ExecutionStatus.CANCELLED,
            "superseded_move",
            None,
            None,
            None,
            UnfinishedReason.OTHER,
        ),
    ],
    ids=[
        "B1-job-cancel-reason",
        "B1-attempt-terminal-reason",
        "B2-job-ttl-exceeded",
        "B2-attempt-ttl-exceeded",
        "B3-payload-usage-limit-false",
        "B3-job-failure-usage-limit",
        "B3-job-failure-usage-exhausted",
        "B4-job-failure-platform-domain",
        "B4-attempt-terminal-event-lost",
        "B5-completed-not-started",
        "B6-failed-agent-domain",
        "B6-failed-environment-domain",
        "B6-failed-simulator-domain",
        "B7-failed-no-failure",
        "B7-failed-grading-domain",
        "B7-canceled-other-reason",
    ],
)
def test_rule_b_job_reasons_and_parity(
    finished_run,  # noqa: F811
    calls,  # noqa: F811
    with_skipped_receipt,
    job_state,
    run_status,
    cancel_reason,
    failure,
    payload_metadata,
    attempt_reason,
    expected_reason,
):
    first, second = calls
    _result(finished_run, first, status="passed")
    if with_skipped_receipt:
        _result(
            finished_run,
            second,
            status="skipped",
            body={"call": None, "failure": None},
        )
    execution = _set_state(
        finished_run,
        job_state=job_state,
        run_status=run_status,
        cancel_reason=cancel_reason,
        failure=failure,
        payload_metadata=payload_metadata,
        attempt_terminal_reason=attempt_reason,
    )

    summary = unfinished_summaries([execution])[execution.id]

    assert summary == UnfinishedSummary(
        count=1,
        total=2,
        reasons=(UnfinishedReasonCount(reason=expected_reason, count=1),),
        resumable=job_state in TERMINAL_JOB_STATES,
    )
    assert summary.count == len(unfinished_executions(finished_run))
    state = resume_state(execution)
    assert summary.resumable == state.resumable
    if job_state in TERMINAL_JOB_STATES:
        assert summary.count == state.unfinished


@pytest.mark.django_db
def test_completed_run_with_result_not_received_is_flagged_resumable(
    finished_run,  # noqa: F811
    calls,  # noqa: F811
):
    first, second = calls
    _result(finished_run, first, status="passed")
    _result(
        finished_run,
        second,
        status="errored",
        body={
            "call": CALL,
            "failure": _failure("platform_sync", "result_not_received"),
        },
    )
    execution = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.COMPLETED,
        run_status=TestExecution.ExecutionStatus.COMPLETED,
    )

    summary = unfinished_summaries([execution])[execution.id]

    assert summary == UnfinishedSummary(
        count=1,
        total=2,
        reasons=(
            UnfinishedReasonCount(reason=UnfinishedReason.PLATFORM_ERROR, count=1),
        ),
        resumable=True,
    )
    assert summary.count == len(unfinished_executions(finished_run))
    state = resume_state(execution)
    assert state.resumable is True
    assert state.unfinished == 1


@pytest.mark.django_db
def test_billable_receipts_including_agent_errors_are_never_counted(
    finished_run,  # noqa: F811
    calls,  # noqa: F811
):
    first, second = calls
    _result(
        finished_run,
        first,
        status="errored",
        body={"call": CALL, "failure": _failure("agent", "target_agent_failed")},
    )
    _result(finished_run, second, status="failed", body={"call": CALL, "failure": None})
    execution = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=TestExecution.ExecutionStatus.FAILED,
    )

    assert unfinished_summaries([execution])[execution.id] is None
    assert unfinished_executions(finished_run) == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "live_status",
    [
        TestExecution.ExecutionStatus.PENDING,
        TestExecution.ExecutionStatus.RUNNING,
        TestExecution.ExecutionStatus.EVALUATING,
    ],
)
def test_live_runs_return_none_with_zero_queries(
    finished_run,  # noqa: F811
    live_status,
):
    execution = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=live_status,
    )

    with CaptureQueriesContext(connection) as queries:
        result = unfinished_summaries([execution])

    assert result == {execution.id: None}
    assert len(queries) == 0


@pytest.mark.django_db
def test_non_hosted_and_pre_allocation_runs_return_none(
    user,
    workspace,
    finished_run,  # noqa: F811
):
    # Non-hosted run (no HostedHarnessJob) -> 1 query, None.
    run_test = RunTest.objects.create(
        name="Plain run test",
        organization=user.organization,
        workspace=workspace,
    )
    plain_execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )
    with CaptureQueriesContext(connection) as queries:
        plain_result = unfinished_summaries([plain_execution])
    assert plain_result == {plain_execution.id: None}
    assert len(queries) == 1

    # Non-terminal hosted job on a settled execution -> None.
    execution = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.CLEANING_UP,
        run_status=TestExecution.ExecutionStatus.FAILED,
    )
    assert unfinished_summaries([execution])[execution.id] is None

    # Hosted run with no HostedHarnessExecution rows (pre-0092) -> None.
    HostedHarnessExecution.no_workspace_objects.filter(job=finished_run).delete()
    execution = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=TestExecution.ExecutionStatus.FAILED,
    )
    assert unfinished_summaries([execution])[execution.id] is None


@pytest.mark.django_db
def test_malformed_json_does_not_raise_and_falls_back(
    finished_run,  # noqa: F811
    calls,  # noqa: F811
):
    first, second = calls
    _result(
        finished_run,
        first,
        status="errored",
        body={"call": None, "failure": "corrupt-not-a-dict"},
    )
    _result(
        finished_run,
        second,
        status="errored",
        body={"call": None, "failure": {"domain": ["unhashable"], "code": 123}},
    )
    execution = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=TestExecution.ExecutionStatus.FAILED,
        failure="corrupt-job-failure",
        payload_metadata="corrupt-metadata",  # type: ignore[arg-type]
    )

    summary = unfinished_summaries([execution])[execution.id]

    assert summary == UnfinishedSummary(
        count=2,
        total=2,
        reasons=(UnfinishedReasonCount(reason=UnfinishedReason.OTHER, count=2),),
        resumable=True,
    )


@pytest.mark.django_db
def test_api_response_shape_orders_reasons_by_count_then_enum(
    auth_client,
    finished_run,  # noqa: F811
):
    environment = finished_run.environment
    run_job, execution, run_calls = _create_sibling_run(
        environment,
        scenario_keys=["scenario-a", "scenario-b"],
        trials=2,
        job_state=HostedHarnessJob.State.CANCELED,
        run_status=TestExecution.ExecutionStatus.CANCELLED,
        cancel_reason="user_canceled",
    )
    # 4 allocations: 2 platform_error, 1 stopped (A1), 1 usage_limit (A2).
    # Order must be platform_error (2), then stopped (1) before usage_limit (1) by enum order.
    _result(
        run_job,
        run_calls[0],
        status="errored",
        body={"call": CALL, "failure": _failure("infrastructure", "call_failed")},
    )
    _result(
        run_job,
        run_calls[1],
        status="errored",
        body={
            "call": CALL,
            "failure": _failure("platform_sync", "result_not_received"),
        },
    )
    _result(
        run_job,
        run_calls[2],
        status="errored",
        body={"call": None, "failure": _failure("platform_sync", "usage_exhausted")},
    )
    _result(
        run_job,
        run_calls[3],
        status="errored",
        body={"call": CALL, "failure": _failure("platform_sync", "user_canceled")},
    )
    # Also mark finished_run fully billable so it appears as null on the same list.
    for call in CallExecution.no_workspace_objects.filter(
        test_execution_id=finished_run.test_execution_id
    ):
        _result(finished_run, call, status="passed")

    response = auth_client.get(
        f"/simulate/run-tests/{environment.run_test_id}/executions/"
    )

    assert response.status_code == 200, response.content
    rows_by_id = {row["id"]: row for row in response.json()["results"]}
    assert rows_by_id[str(execution.id)]["unfinished"] == {
        "count": 4,
        "total": 4,
        "reasons": [
            {"reason": "platform_error", "count": 2},
            {"reason": "stopped", "count": 1},
            {"reason": "usage_limit", "count": 1},
        ],
        "resumable": True,
    }
    assert rows_by_id[str(finished_run.test_execution_id)]["unfinished"] is None


@pytest.mark.django_db
def test_constant_query_count_and_payload_not_loaded(
    auth_client,
    user,
    workspace,
    finished_run,  # noqa: F811
    calls,  # noqa: F811
):
    environment = finished_run.environment
    agent = AgentDefinition.objects.create(
        agent_name="Query count agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=user.organization,
        workspace=workspace,
        languages=["en"],
    )
    pinned_version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    first, _ = calls
    _result(finished_run, first, status="passed")
    first_exec = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.CANCELED,
        run_status=TestExecution.ExecutionStatus.CANCELLED,
        cancel_reason="user_canceled",
    )
    clean_job, clean_ex, clean_calls = _create_sibling_run(
        environment,
        job_state=HostedHarnessJob.State.COMPLETED,
        run_status=TestExecution.ExecutionStatus.COMPLETED,
        cancel_reason=None,
    )
    for call in clean_calls:
        _result(clean_job, call, status="passed")
    TestExecution.no_workspace_objects.filter(
        id__in=[first_exec.id, clean_ex.id]
    ).update(agent_definition=agent, agent_version=pinned_version)

    with CaptureQueriesContext(connection) as selector_one:
        one_summary = unfinished_summaries([first_exec, clean_ex])
    assert len(selector_one) == 2
    assert one_summary[first_exec.id] is not None
    assert one_summary[clean_ex.id] is None
    for query in selector_one:
        # Must never select the raw payload blob; only key-transformed extraction is allowed.
        sql = query["sql"]
        assert '"simulate_hosted_harness_job"."payload",' not in sql
        assert '"simulate_hosted_harness_job"."payload" FROM' not in sql

    url = f"/simulate/run-tests/{environment.run_test_id}/executions/"
    # Warm up auth/cache once before measuring query count.
    assert auth_client.get(url).status_code == 200
    with CaptureQueriesContext(connection) as endpoint_one:
        resp_one = auth_client.get(url)
    assert resp_one.status_code == 200
    assert len(resp_one.json()["results"]) == 2

    # Add 3 more flagged runs -> 4 flagged + 1 unflagged (5 runs total on the page).
    all_execs = [first_exec, clean_ex]
    extra_ids = []
    for _ in range(3):
        run_job, ex, run_calls = _create_sibling_run(environment)
        _result(run_job, run_calls[0], status="passed")
        all_execs.append(ex)
        extra_ids.append(ex.id)
    TestExecution.no_workspace_objects.filter(id__in=extra_ids).update(
        agent_definition=agent, agent_version=pinned_version
    )

    with CaptureQueriesContext(connection) as selector_many:
        many_summaries = unfinished_summaries(all_execs)
    assert len(selector_many) == 2
    assert sum(1 for s in many_summaries.values() if s is not None) == 4

    # Warm up watermark-keyed caches after adding runs so both measurements
    # compare warm-cache query counts.
    assert auth_client.get(url).status_code == 200
    with CaptureQueriesContext(connection) as endpoint_many:
        resp_many = auth_client.get(url)
    assert resp_many.status_code == 200
    assert len(resp_many.json()["results"]) == 5
    assert len(endpoint_many) == len(endpoint_one)


@pytest.mark.django_db
@pytest.mark.parametrize(
    (
        "job_state",
        "run_status",
        "cancel_reason",
        "failure",
        "payload_metadata",
        "attempt_reason",
        "expected_status_reason",
    ),
    [
        (
            HostedHarnessJob.State.CANCELED,
            TestExecution.ExecutionStatus.CANCELLED,
            "user_canceled",
            None,
            None,
            None,
            UnfinishedReason.STOPPED,
        ),
        (
            HostedHarnessJob.State.CANCELED,
            TestExecution.ExecutionStatus.CANCELLED,
            "ttl_exceeded",
            None,
            None,
            None,
            UnfinishedReason.TIMED_OUT,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            None,
            None,
            "ttl_exceeded",
            UnfinishedReason.TIMED_OUT,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            None,
            {"usage_limit": {"allowed": False, "reason": "limit"}},
            None,
            UnfinishedReason.USAGE_LIMIT,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            _failure("infrastructure", "sandbox_lost"),
            None,
            None,
            UnfinishedReason.PLATFORM_ERROR,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            _failure("agent", "agent_crash"),
            None,
            None,
            UnfinishedReason.COULD_NOT_START,
        ),
        (
            HostedHarnessJob.State.COMPLETED,
            TestExecution.ExecutionStatus.COMPLETED,
            None,
            None,
            None,
            None,
            None,
        ),
        (
            HostedHarnessJob.State.FAILED,
            TestExecution.ExecutionStatus.FAILED,
            None,
            None,
            None,
            None,
            None,
        ),
    ],
)
def test_status_reasons_maps_failed_and_cancelled_runs_even_without_allocations(
    finished_run,  # noqa: F811
    job_state,
    run_status,
    cancel_reason,
    failure,
    payload_metadata,
    attempt_reason,
    expected_status_reason,
):
    HostedHarnessExecution.no_workspace_objects.filter(job=finished_run).delete()
    execution = _set_state(
        finished_run,
        job_state=job_state,
        run_status=run_status,
        cancel_reason=cancel_reason,
        failure=failure,
        payload_metadata=payload_metadata,
        attempt_terminal_reason=attempt_reason,
    )

    assert status_reasons([execution])[execution.id] == expected_status_reason
    _, combined_reasons = unfinished_and_status_reasons([execution])
    assert combined_reasons[execution.id] == expected_status_reason


@pytest.mark.django_db
@pytest.mark.parametrize(
    "run_status",
    [
        TestExecution.ExecutionStatus.PENDING,
        TestExecution.ExecutionStatus.RUNNING,
        TestExecution.ExecutionStatus.EVALUATING,
        TestExecution.ExecutionStatus.CANCELLING,
        TestExecution.ExecutionStatus.COMPLETED,
    ],
)
def test_status_reasons_live_and_completed_runs_execute_zero_queries(
    finished_run,  # noqa: F811
    run_status,
):
    execution = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=run_status,
        attempt_terminal_reason="ttl_exceeded",
    )
    with CaptureQueriesContext(connection) as queries:
        result = status_reasons([execution])
    assert result == {execution.id: None}
    assert len(queries) == 0

    _, combined_reasons = unfinished_and_status_reasons([execution])
    assert combined_reasons == {execution.id: None}


@pytest.mark.django_db
def test_job_usage_check_failed_is_platform_error(
    finished_run,  # noqa: F811
):
    with_failure = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=TestExecution.ExecutionStatus.FAILED,
        failure=_failure("platform_sync", "usage_check_failed"),
        payload_metadata={
            "usage_limit": {"allowed": False, "error_code": "usage_check_failed"}
        },
    )
    assert status_reasons([with_failure])[with_failure.id] == (
        UnfinishedReason.PLATFORM_ERROR
    )
    assert unfinished_and_status_reasons([with_failure])[1][with_failure.id] == (
        UnfinishedReason.PLATFORM_ERROR
    )

    without_failure = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=TestExecution.ExecutionStatus.FAILED,
        failure=None,
        payload_metadata={
            "usage_limit": {"allowed": False, "error_code": "usage_check_failed"}
        },
    )
    assert status_reasons([without_failure])[without_failure.id] == (
        UnfinishedReason.PLATFORM_ERROR
    )
    assert unfinished_and_status_reasons([without_failure])[1][without_failure.id] == (
        UnfinishedReason.PLATFORM_ERROR
    )

    credit_limit = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=TestExecution.ExecutionStatus.FAILED,
        failure=None,
        payload_metadata={
            "usage_limit": {"allowed": False, "error_code": "RUN_CREDIT_LIMIT"}
        },
    )
    assert status_reasons([credit_limit])[credit_limit.id] == (
        UnfinishedReason.USAGE_LIMIT
    )
    assert unfinished_and_status_reasons([credit_limit])[1][credit_limit.id] == (
        UnfinishedReason.USAGE_LIMIT
    )


@pytest.mark.django_db
def test_status_reasons_and_combined_never_load_raw_payload(
    finished_run,  # noqa: F811
):
    failed_exec = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=TestExecution.ExecutionStatus.FAILED,
        attempt_terminal_reason="ttl_exceeded",
    )

    for fn in (status_reasons, unfinished_and_status_reasons):
        with CaptureQueriesContext(connection) as queries:
            fn([failed_exec])
        assert len(queries) > 0
        for query in queries:
            sql = query["sql"]
            assert '"simulate_hosted_harness_job"."payload",' not in sql
            assert '"simulate_hosted_harness_job"."payload" FROM' not in sql


@pytest.mark.django_db(transaction=True)
def test_finalize_hosted_execution_updates_status_reason_atomically(
    monkeypatch,
    user,
    workspace,
):
    import asyncio

    from django.db.models import JSONField, Value

    from simulate.temporal.activities import hosted_runner
    from simulate.temporal.types.hosted_runner import FinalizeRunnerInput

    async def _inline(fn, /, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(hosted_runner, "_run_db", _inline)
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")

    run_test = RunTest.objects.create(
        name="Atomic status_reason test",
        organization=user.organization,
        workspace=workspace,
    )

    # (a) Failed with status_reason=None clears stale status_reason and keeps other keys.
    stale_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        execution_metadata={
            "selected_scenario_keys": ["a"],
            "status_reason": "timed_out",
        },
    )
    asyncio.run(
        hosted_runner.finalize_hosted_execution(
            FinalizeRunnerInput(
                test_execution_id=str(stale_exec.id),
                job_phase="failed",
                status_reason=None,
            )
        )
    )
    stale_exec.refresh_from_db()
    assert stale_exec.status == TestExecution.ExecutionStatus.FAILED
    assert stale_exec.execution_metadata == {"selected_scenario_keys": ["a"]}

    # (b) Failed with status_reason="timed_out" sets only that key and keeps other keys.
    timeout_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        execution_metadata={"selected_scenario_keys": ["a"]},
    )
    asyncio.run(
        hosted_runner.finalize_hosted_execution(
            FinalizeRunnerInput(
                test_execution_id=str(timeout_exec.id),
                job_phase="failed",
                status_reason="timed_out",
            )
        )
    )
    timeout_exec.refresh_from_db()
    assert timeout_exec.status == TestExecution.ExecutionStatus.FAILED
    assert timeout_exec.execution_metadata == {
        "selected_scenario_keys": ["a"],
        "status_reason": "timed_out",
    }

    # (c) Cancelled sets status_reason="stopped" and status_reasons reports STOPPED.
    cancelled_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        execution_metadata={"status_reason": "timed_out"},
    )
    asyncio.run(
        hosted_runner.finalize_hosted_execution(
            FinalizeRunnerInput(
                test_execution_id=str(cancelled_exec.id),
                job_phase="cancelled",
            )
        )
    )
    cancelled_exec.refresh_from_db()
    assert cancelled_exec.status == TestExecution.ExecutionStatus.CANCELLED
    assert cancelled_exec.execution_metadata["status_reason"] == "stopped"
    assert status_reasons([cancelled_exec])[cancelled_exec.id] == (
        UnfinishedReason.STOPPED
    )

    # (d) _record_status_reason(id, None) on JSON null or {} does not error and leaves {}.
    empty_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        execution_metadata={},
    )
    hosted_runner._record_status_reason(empty_exec.id, None)
    empty_exec.refresh_from_db()
    assert empty_exec.execution_metadata == {}

    null_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
    )
    TestExecution.no_workspace_objects.filter(id=null_exec.id).update(
        execution_metadata=Value(None, output_field=JSONField())
    )
    hosted_runner._record_status_reason(null_exec.id, None)
    null_exec.refresh_from_db()
    assert null_exec.execution_metadata == {}


@pytest.mark.django_db(transaction=True)
def test_status_reasons_covers_sdk_runner_timeout_and_native_usage_limit(
    monkeypatch,
    user,
    workspace,
):
    import asyncio

    from temporalio.exceptions import ActivityError, TimeoutType
    from temporalio.exceptions import TimeoutError as ActivityTimeoutError

    from simulate.services.harness_usage import NATIVE_RUN_BUDGET_KEY
    from simulate.temporal.activities import hosted_runner
    from simulate.temporal.types.hosted_runner import (
        FinalizeRunnerInput,
        RunHostedJobOutput,
    )
    from simulate.temporal.workflows.simulation_runner_workflow import (
        _failure_reason_from_exception,
        _failure_reason_from_outcome,
    )

    async def _inline(fn, /, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(hosted_runner, "_run_db", _inline)
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")

    timeout_exc = ActivityError(
        "sdk job timed out",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="run_hosted_sdk_job",
        activity_id="2",
        retry_state=None,
    )
    timeout_exc.__cause__ = ActivityTimeoutError(
        "start_to_close exceeded",
        type=TimeoutType.START_TO_CLOSE,
        last_heartbeat_details=[],
    )
    assert _failure_reason_from_exception(timeout_exc) == "timed_out"

    heartbeat_exc = ActivityError(
        "worker lost",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="run_hosted_sdk_job",
        activity_id="2",
        retry_state=None,
    )
    heartbeat_exc.__cause__ = ActivityTimeoutError(
        "heartbeat missed",
        type=TimeoutType.HEARTBEAT,
        last_heartbeat_details=[],
    )
    assert _failure_reason_from_exception(heartbeat_exc) == "platform_error"
    assert (
        _failure_reason_from_outcome(
            RunHostedJobOutput(
                phase="completed", return_code=0, submission_status="failed"
            )
        )
        == "platform_error"
    )

    run_test = RunTest.objects.create(
        name="SDK & native run test",
        organization=user.organization,
        workspace=workspace,
    )
    sdk_execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
    )
    asyncio.run(
        hosted_runner.finalize_hosted_execution(
            FinalizeRunnerInput(
                test_execution_id=str(sdk_execution.id),
                job_phase="failed",
                status_reason="timed_out",
            )
        )
    )
    sdk_execution.refresh_from_db()
    assert sdk_execution.status == TestExecution.ExecutionStatus.FAILED

    native_limit_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.FAILED,
        execution_metadata={
            NATIVE_RUN_BUDGET_KEY: {"limit_reached_at": "2026-12-09T00:00:00Z"}
        },
    )
    native_check_err_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.FAILED,
        execution_metadata={
            NATIVE_RUN_BUDGET_KEY: {
                "usage_limit": {"allowed": False, "error_code": "usage_check_failed"}
            }
        },
    )

    reasons = status_reasons([sdk_execution, native_limit_exec, native_check_err_exec])
    assert reasons == {
        sdk_execution.id: UnfinishedReason.TIMED_OUT,
        native_limit_exec.id: UnfinishedReason.USAGE_LIMIT,
        native_check_err_exec.id: UnfinishedReason.PLATFORM_ERROR,
    }


@pytest.mark.django_db
def test_runs_list_and_v3_detail_expose_status_reason(
    auth_client,
    finished_run,  # noqa: F811
):
    environment = finished_run.environment
    timed_out_job, timed_out_exec, _ = _create_sibling_run(
        environment,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=TestExecution.ExecutionStatus.FAILED,
        cancel_reason=None,
    )
    timed_out_exec = _set_state(
        timed_out_job,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=TestExecution.ExecutionStatus.FAILED,
        attempt_terminal_reason="ttl_exceeded",
    )
    completed_exec = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.COMPLETED,
        run_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    for call in CallExecution.no_workspace_objects.filter(
        test_execution_id=completed_exec.id
    ):
        _result(finished_run, call, status="passed")

    list_resp = auth_client.get(
        f"/simulate/run-tests/{environment.run_test_id}/executions/"
    )
    assert list_resp.status_code == 200, list_resp.content
    rows = {row["id"]: row for row in list_resp.json()["results"]}
    assert rows[str(timed_out_exec.id)]["status"] == "Failed"
    assert rows[str(timed_out_exec.id)]["status_reason"] == "timed_out"
    assert rows[str(completed_exec.id)]["status"] == "Completed"
    assert rows[str(completed_exec.id)]["status_reason"] is None

    detail_resp = auth_client.get(
        f"/simulate/v3/test-executions/{timed_out_exec.id}/calls/"
    )
    assert detail_resp.status_code == 200, detail_resp.content
    assert detail_resp.json()["execution"]["status_reason"] == "timed_out"
