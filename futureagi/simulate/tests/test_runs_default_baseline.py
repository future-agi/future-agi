"""Server-side default baseline, run numbers, ids filtering and summary metadata on
`GET /simulate/run-tests/{id}/executions/`."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    RunTest,
    TestExecution,
)
from simulate.models.harness_versioning import (
    HarnessEnvironmentVersion,
    HarnessSuiteVersion,
    VersionOrigin,
    VersionStatus,
)
from simulate.tests.test_rerun_calls_in_run import (  # noqa: F401
    calls,
    finished_run,
)
from simulate.tests.test_run_resume import _result
from simulate.tests.test_run_unfinished import _create_sibling_run, _set_state


def _score_call(job: HostedHarnessJob, call: CallExecution, status: str = "passed"):
    _result(job, call, status=status)
    call.call_metadata = {
        **(call.call_metadata or {}),
        "harness_outcome_status": status,
    }
    call.save(update_fields=["call_metadata"])


def _ensure_versions(
    environment: HostedHarnessJob,
) -> tuple[HarnessEnvironmentVersion, HarnessSuiteVersion]:
    env_version = environment.environment_version
    if env_version is None:
        env_version = HarnessEnvironmentVersion.no_workspace_objects.create(
            job=environment,
            organization=environment.organization,
            workspace=environment.workspace,
            version_number=1,
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.AUTHORING,
            hash="sha256:env-v1",
            archive_object_key="harness/env-v1.tar.gz",
            archive_sha256="a" * 64,
            archive_size=1024,
        )
    suite_version = environment.suite_version
    if suite_version is None:
        suite_version = HarnessSuiteVersion.no_workspace_objects.create(
            job=environment,
            organization=environment.organization,
            workspace=environment.workspace,
            version_number=1,
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.AUTHORING,
            hash="sha256:suite-v1",
            archive_object_key="harness/suite-v1.tar.gz",
            archive_sha256="b" * 64,
            archive_size=1024,
            scenario_count=2,
        )
    return env_version, suite_version


@pytest.fixture
def four_pinned_runs(user, workspace, finished_run):  # noqa: F811
    """Four COMPLETED scored runs on the same (environment_version, suite_version) pin,
    ordered oldest -> newest."""
    environment = finished_run.environment
    env_version, suite_version = _ensure_versions(environment)
    agent = AgentDefinition.objects.create(
        agent_name="Baseline agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=user.organization,
        workspace=workspace,
        languages=["en"],
    )
    agent_version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )

    first_exec = _set_state(
        finished_run,
        job_state=HostedHarnessJob.State.COMPLETED,
        run_status=TestExecution.ExecutionStatus.COMPLETED,
        cancel_reason=None,
    )
    first_calls = list(
        CallExecution.no_workspace_objects.filter(
            test_execution_id=first_exec.id
        ).order_by("call_metadata__harness_scenario_key", "id")
    )
    for call in first_calls:
        _score_call(finished_run, call, status="passed")

    runs: list[tuple[HostedHarnessJob, TestExecution, list[CallExecution]]] = [
        (finished_run, first_exec, first_calls)
    ]
    for _ in range(3):
        job, ex, run_calls = _create_sibling_run(
            environment,
            job_state=HostedHarnessJob.State.COMPLETED,
            run_status=TestExecution.ExecutionStatus.COMPLETED,
            cancel_reason=None,
        )
        for call in run_calls:
            _score_call(job, call, status="passed")
        runs.append((job, ex, run_calls))

    base_time = timezone.now() - timedelta(minutes=10)
    for idx, (job, ex, _) in enumerate(runs):
        TestExecution.no_workspace_objects.filter(id=ex.id).update(
            created_at=base_time + timedelta(minutes=idx),
            agent_definition=agent,
            agent_version=agent_version,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            environment_version=env_version,
            suite_version=suite_version,
            agent_version=agent_version,
        )
        ex.refresh_from_db()
        job.refresh_from_db()

    return environment, runs


@pytest.mark.django_db
def test_default_baseline_is_earliest_scored_run_across_pages(
    auth_client,
    four_pinned_runs,
):
    environment, runs = four_pinned_runs
    oldest_job, oldest_exec, oldest_calls = runs[0]
    # Give the oldest run a distinct 50% rate so its KPIs cannot match runs 2..4 by accident.
    HostedHarnessReceipt.no_workspace_objects.filter(
        job=oldest_job, execution__call_execution=oldest_calls[1]
    ).delete()
    _score_call(oldest_job, oldest_calls[1], status="failed")

    url = f"/simulate/run-tests/{environment.run_test_id}/executions/"
    page1 = auth_client.get(f"{url}?page=1&limit=2")
    assert page1.status_code == 200, page1.content
    page1_rows = page1.json()["results"]
    assert len(page1_rows) == 2

    page2 = auth_client.get(f"{url}?page=2&limit=2")
    assert page2.status_code == 200, page2.content
    oldest_row = {row["id"]: row for row in page2.json()["results"]}[
        str(oldest_exec.id)
    ]

    for row in page1_rows:
        base = row["default_baseline"]
        assert base is not None
        assert base["id"] == str(oldest_exec.id)
        assert base["run_number"] == 1
        assert base["graded_pass_rate"] == oldest_row["graded_pass_rate"]
        assert base["scenario_pass_rate"] == oldest_row["scenario_pass_rate"]
        assert base["scenarios_flaky"] == oldest_row["scenarios_flaky"]


@pytest.mark.django_db
def test_default_baseline_skips_unscored_first_run(
    auth_client,
    four_pinned_runs,
):
    environment, runs = four_pinned_runs
    oldest_job, _, oldest_calls = runs[0]
    _, second_exec, _ = runs[1]

    HostedHarnessReceipt.no_workspace_objects.filter(job=oldest_job).delete()
    for call in oldest_calls:
        meta = dict(call.call_metadata or {})
        meta.pop("harness_outcome_status", None)
        call.call_metadata = meta
        call.save(update_fields=["call_metadata"])

    resp = auth_client.get(
        f"/simulate/run-tests/{environment.run_test_id}/executions/?page=1&limit=2"
    )
    assert resp.status_code == 200, resp.content
    for row in resp.json()["results"]:
        assert row["default_baseline"]["id"] == str(second_exec.id)
        assert row["default_baseline"]["run_number"] == 2


@pytest.mark.django_db
def test_default_baseline_skips_three_unscored_runs(
    auth_client,
    four_pinned_runs,
):
    environment, runs = four_pinned_runs
    for job, _, run_calls in runs[:3]:
        HostedHarnessReceipt.no_workspace_objects.filter(job=job).delete()
        for call in run_calls:
            meta = dict(call.call_metadata or {})
            meta.pop("harness_outcome_status", None)
            call.call_metadata = meta
            call.save(update_fields=["call_metadata"])

    scored_exec = runs[3][1]
    resp = auth_client.get(
        f"/simulate/run-tests/{environment.run_test_id}/executions/?page=1&limit=4"
    )
    assert resp.status_code == 200, resp.content
    for row in resp.json()["results"]:
        assert row["default_baseline"] is not None
        assert row["default_baseline"]["id"] == str(scored_exec.id)
        assert row["default_baseline"]["run_number"] == 4


@pytest.mark.django_db
def test_default_baseline_null_for_unpinned_run(
    auth_client,
    four_pinned_runs,
):
    environment, runs = four_pinned_runs
    newest_job, newest_exec, _ = runs[-1]
    HostedHarnessJob.no_workspace_objects.filter(id=newest_job.id).update(
        environment_version=None,
        suite_version=None,
        locked_version=None,
    )

    resp = auth_client.get(
        f"/simulate/run-tests/{environment.run_test_id}/executions/?page=1&limit=4"
    )
    assert resp.status_code == 200, resp.content
    rows = {row["id"]: row for row in resp.json()["results"]}
    assert rows[str(newest_exec.id)]["default_baseline"] is None
    assert rows[str(runs[0][1].id)]["default_baseline"]["id"] == str(runs[0][1].id)


@pytest.mark.django_db
def test_default_baseline_per_pin(
    auth_client,
    four_pinned_runs,
):
    environment, runs = four_pinned_runs
    # Newest 2 runs form a second pin: (environment_version, None).
    HostedHarnessJob.no_workspace_objects.filter(
        id__in=[runs[2][0].id, runs[3][0].id]
    ).update(suite_version=None)

    resp = auth_client.get(
        f"/simulate/run-tests/{environment.run_test_id}/executions/?page=1&limit=4"
    )
    assert resp.status_code == 200, resp.content
    rows = {row["id"]: row for row in resp.json()["results"]}

    assert rows[str(runs[0][1].id)]["default_baseline"]["id"] == str(runs[0][1].id)
    assert rows[str(runs[1][1].id)]["default_baseline"]["id"] == str(runs[0][1].id)
    assert rows[str(runs[2][1].id)]["default_baseline"]["id"] == str(runs[2][1].id)
    assert rows[str(runs[3][1].id)]["default_baseline"]["id"] == str(runs[2][1].id)


@pytest.mark.django_db
def test_run_number_matches_list_ordinal(
    auth_client,
    four_pinned_runs,
):
    environment, _ = four_pinned_runs
    url = f"/simulate/run-tests/{environment.run_test_id}/executions/"

    for page, offset in ((1, 0), (2, 2)):
        resp = auth_client.get(f"{url}?page={page}&limit=2")
        assert resp.status_code == 200, resp.content
        body = resp.json()
        count = body["count"]
        for index, row in enumerate(body["results"]):
            assert row["run_number"] == count - offset - index


@pytest.mark.django_db
def test_executions_query_count_constant_across_pins(
    auth_client,
    four_pinned_runs,
):
    environment, runs = four_pinned_runs
    url = f"/simulate/run-tests/{environment.run_test_id}/executions/?page=1&limit=4"

    assert auth_client.get(url).status_code == 200
    with CaptureQueriesContext(connection) as one_pin_queries:
        resp_one = auth_client.get(url)
    assert resp_one.status_code == 200

    HostedHarnessJob.no_workspace_objects.filter(
        id__in=[runs[2][0].id, runs[3][0].id]
    ).update(suite_version=None)

    assert auth_client.get(url).status_code == 200
    with CaptureQueriesContext(connection) as two_pin_queries:
        resp_two = auth_client.get(url)
    assert resp_two.status_code == 200

    assert len(two_pin_queries) == len(one_pin_queries)


@pytest.mark.django_db
def test_ids_param_filters_and_counts(
    auth_client,
    four_pinned_runs,
):
    environment, runs = four_pinned_runs
    url = f"/simulate/run-tests/{environment.run_test_id}/executions/"
    id2 = runs[1][1].id
    id4 = runs[3][1].id

    resp = auth_client.get(f"{url}?ids={id2},{id4}&page=1&limit=10")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body["count"] == 2
    by_id = {row["id"]: row for row in body["results"]}
    assert set(by_id) == {str(id2), str(id4)}
    assert by_id[str(id2)]["run_number"] == 2
    assert by_id[str(id4)]["run_number"] == 4

    foreign = auth_client.get(f"{url}?ids={uuid.uuid4()}")
    assert foreign.status_code == 200
    assert foreign.json()["count"] == 0
    assert foreign.json()["results"] == []

    bad = auth_client.get(f"{url}?ids=not-a-uuid")
    assert bad.status_code == 400

    too_many = ",".join(str(uuid.uuid4()) for _ in range(101))
    capped = auth_client.get(f"{url}?ids={too_many}")
    assert capped.status_code == 400


@pytest.mark.django_db
def test_summary_rows_carry_stop_reason_and_agent_version(
    auth_client,
    four_pinned_runs,
):
    environment, runs = four_pinned_runs
    timed_out_job, timed_out_exec, _ = runs[-1]
    timed_out_exec = _set_state(
        timed_out_job,
        job_state=HostedHarnessJob.State.FAILED,
        run_status=TestExecution.ExecutionStatus.FAILED,
        attempt_terminal_reason="ttl_exceeded",
    )

    resp = auth_client.get(
        f"/simulate/run-tests/{environment.run_test_id}/executions/?summary=true"
    )
    assert resp.status_code == 200, resp.content
    rows = {row["id"]: row for row in resp.json()["results"]}

    timed_out_row = rows[str(timed_out_exec.id)]
    assert "stop" in timed_out_row
    assert timed_out_row["status_reason"] == "timed_out"
    assert timed_out_exec.agent_version is not None
    assert timed_out_row["agent_version"] == timed_out_exec.agent_version.version_name

    completed_row = rows[str(runs[0][1].id)]
    assert "stop" in completed_row
    assert completed_row["status_reason"] is None
    assert runs[0][1].agent_version is not None
    assert completed_row["agent_version"] == runs[0][1].agent_version.version_name


@pytest.mark.django_db
def test_summary_query_count_constant_for_failed_runs_without_jobs(
    auth_client,
    user,
    workspace,
):
    agent = AgentDefinition.objects.create(
        agent_name="Summary query count agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=user.organization,
        workspace=workspace,
        languages=["en"],
    )
    agent_version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    run_test = RunTest.objects.create(
        name="Summary query count run test",
        organization=user.organization,
        workspace=workspace,
    )
    TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        agent_version=agent_version,
        status=TestExecution.ExecutionStatus.FAILED,
        execution_metadata={"status_reason": "timed_out"},
    )

    url = f"/simulate/run-tests/{run_test.id}/executions/?summary=true"
    assert auth_client.get(url).status_code == 200
    with CaptureQueriesContext(connection) as one_queries:
        resp_one = auth_client.get(url)
    assert resp_one.status_code == 200
    assert len(resp_one.json()["results"]) == 1
    assert resp_one.json()["results"][0]["status_reason"] == "timed_out"

    for idx in range(4):
        TestExecution.objects.create(
            run_test=run_test,
            agent_definition=agent,
            agent_version=agent_version,
            status=(
                TestExecution.ExecutionStatus.CANCELLED
                if idx % 2 == 0
                else TestExecution.ExecutionStatus.FAILED
            ),
            execution_metadata={
                "status_reason": "stopped" if idx % 2 == 0 else "timed_out"
            },
        )

    with CaptureQueriesContext(connection) as five_queries:
        resp_five = auth_client.get(url)
    assert resp_five.status_code == 200
    assert len(resp_five.json()["results"]) == 5
    assert len(five_queries) == len(one_queries)
