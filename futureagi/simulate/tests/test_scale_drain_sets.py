"""Keep the scale drain gate's finished sets in step with the models they read.

load/scale_check/finished_sets.json says, for each state column the scale checker watches, which
values mean the work is finished and which mean it is still in flight. A new state added to one of
these enums must be classified there, or this test fails; so must a renamed table or column, since
every query the drain adapter builds is run here against the real schema.
"""

import importlib
import importlib.util
import pathlib

import pytest
from django.apps import apps
from django.db import connection

SCALE_CHECK = pathlib.Path(__file__).resolve().parents[3] / "load" / "scale_check"


def _load_drain():
    spec = importlib.util.spec_from_file_location(
        "scale_drain", SCALE_CHECK / "scale_drain.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


drain = _load_drain()
SETS = drain.load_sets()
STATE_CHECKS = sorted(n for n, c in SETS["checks"].items() if c["kind"] == "state")
ALL_CHECKS = sorted(SETS["checks"])


def _enum_values(path):
    module_path, _, attr = path.partition(":")
    found = importlib.import_module(module_path)
    for part in attr.split("."):
        found = getattr(found, part)
    return {member.value for member in found}


@pytest.mark.parametrize("name", STATE_CHECKS)
def test_every_enum_value_is_classified_as_finished_or_in_flight(name):
    check = SETS["checks"][name]
    classified = set(check["finished"]) | set(check["non_terminal"])
    real = _enum_values(check["enum"])
    assert real == classified, (
        f"{name}: add new values to load/scale_check/finished_sets.json as finished or "
        f"non_terminal (not classified: {sorted(real - classified)}; no longer in the enum: "
        f"{sorted(classified - real)})"
    )


@pytest.mark.parametrize("name", ALL_CHECKS)
def test_each_check_names_the_model_table_and_state_column(name):
    check = SETS["checks"][name]
    model = apps.get_model(check["model"])
    assert model._meta.db_table == check["table"]
    assert check["from"].split()[0] == check["table"]
    if check["kind"] == "state":
        alias, _, column = check["column"].partition(".")
        assert alias == "t"
        assert model._meta.get_field(column).column == column


def _run(sql):
    assert connection.vendor == "postgresql", (
        "the drain queries are written for PostgreSQL"
    )
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchone()[0]


@pytest.mark.django_db
@pytest.mark.parametrize("name", ALL_CHECKS)
def test_the_drain_query_runs_against_the_real_schema(name):
    sql = drain.query(name, SETS["checks"][name], [])
    assert _run(sql) == 0


@pytest.mark.django_db
@pytest.mark.parametrize("journey", sorted(SETS["work"]))
def test_the_work_counts_run_against_the_real_schema(journey):
    spec = SETS["work"][journey]
    for group in ("terminal", "failed", "reaped"):
        for i, item in enumerate(spec[group]):
            check = SETS["checks"][item["check"]]
            sql = drain.work_query(
                f"work.{group}.{i}", check, [], item["values"], item.get("and")
            )
            assert _run(sql) == 0


def test_every_infra_reading_belongs_to_a_known_journey():
    known = {"j1", "j2", "j3", "j4", "j5", "j6", "j7", "smoke"}
    for name, journeys in SETS["infra"].items():
        assert set(journeys) <= known, name


# The tests above run each query on empty tables, which proves the names and the
# joins but not what a row counts as. The ones below seed real rows.


class _DatabaseFetch:
    """What the drain adapter asks of Postgres, answered by the test database."""

    def count(self, sql):
        return _run(sql)

    def infra(self, name):
        return 0


def _seed_test_execution(column):
    def seed(org, user, workspace, value, **others):
        from simulate.models import RunTest, TestExecution

        run_test = RunTest.objects.create(
            name="Scale run", organization=org, workspace=workspace
        )
        return TestExecution.objects.create(
            run_test=run_test, **{column: value}, **others
        )

    return seed


def _seed_call_execution(org, user, workspace, value):
    from simulate.models import CallExecution, RunTest, Scenarios, TestExecution

    run_test = RunTest.objects.create(
        name="Scale run", organization=org, workspace=workspace
    )
    execution = TestExecution.objects.create(run_test=run_test, status="completed")
    scenario = Scenarios.objects.create(
        name="Scale scenario", source="test", organization=org, workspace=workspace
    )
    return CallExecution.objects.create(
        test_execution=execution, scenario=scenario, status=value
    )


def _seed_scenario(org, user, workspace, value, dataset=None):
    from simulate.models import Scenarios

    return Scenarios.objects.create(
        name="Scale scenario",
        source="test",
        organization=org,
        workspace=workspace,
        status=value,
        dataset=dataset,
    )


def _dataset(org, user):
    from model_hub.models.choices import DatasetSourceChoices, ModelTypes
    from model_hub.models.develop_dataset import Dataset

    return Dataset.objects.create(
        name="Scale dataset",
        organization=org,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        column_order=[],
        column_config={},
    )


def _seed_column(org, user, workspace, value, dataset=None, deleted=False):
    from model_hub.models.choices import DataTypeChoices, SourceChoices
    from model_hub.models.develop_dataset import Column

    return Column.objects.create(
        name="Scale column",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
        dataset=dataset or _dataset(org, user),
        status=value,
        deleted=deleted,
    )


def _generated_scenario(org, user, workspace, scenario_status, column_statuses):
    """A dataset scenario and the columns its row and column generation left on its dataset."""
    dataset = _dataset(org, user)
    for status in column_statuses:
        _seed_column(org, user, workspace, status, dataset)
    return _seed_scenario(org, user, workspace, scenario_status, dataset)


# Journey 4 reads three tables whose rows are written by the investigation worker. These tests
# seed them the way the worker leaves them.


def _project(org, workspace):
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.objects.create(
        name="Scale project",
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
        session_config=[],
    )


def _investigation(
    org,
    workspace,
    project,
    *,
    job_state="completed",
    attempt_status="completed",
    execution_status="completed",
    grouping_status="not_required",
    is_current=True,
    report=True,
):
    """One trace investigation: a job, its attempt and (unless `report` is false) its report."""
    import uuid

    from django.utils import timezone

    from tracer.models.trace_investigation import (
        InvestigationWorkload,
        TraceInvestigationAttempt,
        TraceInvestigationJob,
        TraceInvestigationReport,
        TraceInvestigationSource,
    )

    now = timezone.now()
    trace_id = uuid.uuid4()
    job = TraceInvestigationJob.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        project=project,
        workload_type=InvestigationWorkload.TRACE,
        trace_id=trace_id,
        state=job_state,
        not_before=now,
    )
    attempt = TraceInvestigationAttempt.no_workspace_objects.create(
        job=job,
        generation=1,
        worker_id="scale",
        engine_version="omega-v1",
        status=attempt_status,
        lease_token_digest="0" * 64,
        lease_expires_at=now,
        read_cutoff=now,
        memory_snapshot_id="snapshot",
        memory_digest="sha256:" + "0" * 64,
    )
    if not report:
        return job, attempt, None
    made = TraceInvestigationReport.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        project=project,
        source=TraceInvestigationSource.OMEGA,
        workload_type=InvestigationWorkload.TRACE,
        trace_id=trace_id,
        recorded_at=now,
        is_current=is_current,
        job=job,
        attempt=attempt,
        idempotency_key=str(uuid.uuid4()),
        result_digest="sha256:" + "1" * 64,
        contract_version="v1",
        evidence_digest="sha256:" + "2" * 64,
        execution_status=execution_status,
        outcome="success",
        coverage_scope="trace",
        observed_span_count=1,
        read_complete=True,
        future_arrivals_known=False,
        model_calls=1,
        input_tokens=1,
        output_tokens=1,
        cost_status="known",
        grouping_status=grouping_status,
    )
    return job, attempt, made


def _seed_investigation_job(org, user, workspace, value):
    return _investigation(
        org, workspace, _project(org, workspace), job_state=value, report=False
    )


def _seed_investigation_attempt(org, user, workspace, value):
    return _investigation(
        org, workspace, _project(org, workspace), attempt_status=value, report=False
    )


def _seed_investigation_report(org, user, workspace, value):
    return _investigation(
        org, workspace, _project(org, workspace), grouping_status=value
    )


# Journey 1 reads the hosted-harness tables. These rows carry only what their constraints need.


def _hosted_job(org, workspace, state="completed", attempt_number=1):
    import uuid

    from django.utils import timezone

    from simulate.models.hosted_harness import HostedHarnessJob

    return HostedHarnessJob.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=str(uuid.uuid4()),
        request_digest="sha256:" + "0" * 64,
        schema_version="v1",
        payload={},
        state=state,
        current_attempt_number=attempt_number,
        seed=1,
        scenario_count=1,
        artifact_level="summary",
        max_artifact_bytes=1,
        deadline_at=timezone.now(),
    )


def _hosted_attempt(job, state="completed", number=1):
    from django.utils import timezone

    from simulate.models.hosted_harness import HostedHarnessAttempt

    return HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=number,
        token_hash="0" * 64,
        fence_hash="0" * 64,
        expires_at=timezone.now(),
        state=state,
    )


def _control_chat_lease(org, workspace, state):
    """A job's control-only chat lease, as the attempt cleanup leaves a deleted chat's."""
    from django.utils import timezone

    from simulate.models.hosted_harness import (
        HostedHarnessConversation,
        HostedHarnessConversationLease,
    )

    job = _hosted_job(org, workspace)
    chat = HostedHarnessConversation.no_workspace_objects.create(
        job=job, organization=org, workspace=workspace
    )
    return HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=chat,
        control_only=True,
        provider_ref="sandbox-1",
        state=state,
        token_hash="0" * 64,
        fence_hash="0" * 64,
        expires_at=timezone.now(),
    )


SEEDERS = {
    "TestExecution.status": _seed_test_execution("status"),
    "TestExecution.eval_explanation_summary_status": _seed_test_execution(
        "eval_explanation_summary_status"
    ),
    "CallExecution.status": _seed_call_execution,
    "Scenarios.status": _seed_scenario,
    "Column.status": _seed_column,
    "TraceInvestigationJob.state": _seed_investigation_job,
    "TraceInvestigationAttempt.status": _seed_investigation_attempt,
    "TraceInvestigationReport.grouping_status": _seed_investigation_report,
}
SEEDED_VALUES = [
    (name, value)
    for name in sorted(SEEDERS)
    for value in sorted(
        SETS["checks"][name]["finished"] + SETS["checks"][name]["non_terminal"]
    )
]


@pytest.mark.django_db
@pytest.mark.parametrize(("name", "value"), SEEDED_VALUES)
def test_a_real_row_counts_as_in_flight_exactly_when_its_value_is_not_finished(
    name, value, organization, user, workspace
):
    SEEDERS[name](organization, user, workspace, value)
    check = SETS["checks"][name]
    sql = drain.query(name, check, [str(organization.id)])
    expected = 0 if value in check["finished"] else 1
    assert _run(sql) == expected, f"{name} = {value}"


@pytest.mark.django_db
def test_a_j2_run_that_rests_at_the_default_summary_status_drains(
    organization, user, workspace
):
    """Nothing asks for the explanation summary during a scale run, so every test
    execution keeps the model's default, pending, once it has finished grading."""
    from simulate.models import TestExecution

    for status in ("completed", "completed", "failed"):
        _seed_test_execution("status")(organization, user, workspace, status)
    assert (
        TestExecution.objects.filter(eval_explanation_summary_status="pending").count()
        == 3
    )

    snapshot = drain.collect("j2", [str(organization.id)], _DatabaseFetch())

    assert snapshot["in_flight"] == 0
    assert drain.is_drained(snapshot)
    assert snapshot["total_terminal"] == 3
    assert snapshot["failed_count"] == 1


@pytest.mark.django_db
def test_a_j2_summary_that_is_running_is_still_in_flight(organization, user, workspace):
    _seed_test_execution("eval_explanation_summary_status")(
        organization, user, workspace, "running", status="completed"
    )

    snapshot = drain.collect("j2", [str(organization.id)], _DatabaseFetch())

    assert snapshot["in_flight"] == 1
    assert not drain.is_drained(snapshot)


@pytest.mark.django_db
def test_a_j3_run_with_a_column_that_ended_partly_completed_drains(
    organization, user, workspace
):
    """A column whose cells did not all complete ends PartialCompleted; it is
    terminal. A run with one errored cell must still drain."""
    dataset = _dataset(organization, user)
    for status in ("Completed", "PartialCompleted", "Failed"):
        _seed_column(organization, user, workspace, status, dataset)
    _seed_scenario(organization, user, workspace, "Completed")

    snapshot = drain.collect("j3", [str(organization.id)], _DatabaseFetch())

    assert snapshot["in_flight"] == 0
    assert drain.is_drained(snapshot)
    assert snapshot["total_terminal"] == 1


@pytest.mark.django_db
def test_a_j3_column_that_is_still_editing_or_running_is_in_flight(
    organization, user, workspace
):
    dataset = _dataset(organization, user)
    for status in ("Editing", "Inactive", "Running"):
        _seed_column(organization, user, workspace, status, dataset)

    snapshot = drain.collect("j3", [str(organization.id)], _DatabaseFetch())

    assert snapshot["in_flight"] == 3


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("grouping_status", "is_current", "in_flight"),
    [
        ("completed", True, 0),
        ("not_required", True, 0),
        ("failed", True, 0),
        ("pending", True, 1),
        # A late report from a superseded or expired attempt is stored stale and not
        # current, and nothing ever moves it on.
        ("stale", False, 0),
        ("stale", True, 0),
        # A pending report that a newer report replaced is left pending and not current.
        ("pending", False, 0),
    ],
)
def test_a_j4_report_is_in_flight_only_when_it_is_current_and_still_pending(
    grouping_status, is_current, in_flight, organization, workspace
):
    project = _project(organization, workspace)
    _investigation(
        organization,
        workspace,
        project,
        grouping_status=grouping_status,
        is_current=is_current,
    )

    snapshot = drain.collect("j4", [str(organization.id)], _DatabaseFetch())

    checks = {c["name"]: c["violations"] for c in snapshot["details"]["checks"]}
    assert checks["TraceInvestigationReport.grouping_status"] == in_flight
    assert snapshot["in_flight"] == in_flight


@pytest.mark.django_db
def test_a_j4_run_with_a_late_and_a_superseded_report_still_drains(
    organization, workspace
):
    project = _project(organization, workspace)
    _investigation(organization, workspace, project)
    _investigation(
        organization, workspace, project, grouping_status="stale", is_current=False
    )
    _investigation(
        organization, workspace, project, grouping_status="pending", is_current=False
    )

    snapshot = drain.collect("j4", [str(organization.id)], _DatabaseFetch())

    assert snapshot["in_flight"] == 0
    assert drain.is_drained(snapshot)


@pytest.mark.django_db
def test_the_j4_failed_count_counts_each_job_that_failed_once(organization, workspace):
    project = _project(organization, workspace)
    # Succeeded.
    _investigation(organization, workspace, project)
    # The investigation itself failed; the worker still settles the job completed.
    _investigation(
        organization,
        workspace,
        project,
        execution_status="failed",
    )
    # Retries ran out: the job was cancelled and no report was written.
    _investigation(
        organization,
        workspace,
        project,
        job_state="cancelled",
        attempt_status="expired",
        report=False,
    )
    # The investigation read the trace but its findings could not be grouped.
    _investigation(
        organization,
        workspace,
        project,
        grouping_status="failed",
    )
    # A cancelled job whose current report also failed counts once, not twice.
    _investigation(
        organization,
        workspace,
        project,
        job_state="cancelled",
        execution_status="failed",
    )
    # A failed report that a completed one replaced is not the job's outcome.
    _investigation(
        organization,
        workspace,
        project,
        execution_status="failed",
        is_current=False,
    )

    snapshot = drain.collect("j4", [str(organization.id)], _DatabaseFetch())

    assert snapshot["total_terminal"] == 6
    assert snapshot["failed_count"] == 4
    assert snapshot["in_flight"] == 0


@pytest.mark.django_db
def test_a_j4_job_that_has_not_finished_is_in_flight_and_not_a_failure(
    organization, workspace
):
    project = _project(organization, workspace)
    _investigation(
        organization,
        workspace,
        project,
        job_state="running",
        attempt_status="claimed",
        report=False,
    )

    snapshot = drain.collect("j4", [str(organization.id)], _DatabaseFetch())

    assert snapshot["failed_count"] == 0
    assert snapshot["in_flight"] == 2


@pytest.mark.django_db
def test_a_j3_scenario_whose_generation_failed_counts_as_a_failure_though_it_says_completed(
    organization, user, workspace
):
    """Add-rows and add-columns mark the dataset's columns Failed and leave the scenario's own
    status alone, so a run in which every generation failed must not read as clean."""
    _generated_scenario(
        organization, user, workspace, "Completed", ["Failed", "Failed"]
    )
    _generated_scenario(organization, user, workspace, "Completed", ["Completed"])

    snapshot = drain.collect("j3", [str(organization.id)], _DatabaseFetch())

    assert snapshot["total_terminal"] == 2
    assert snapshot["failed_count"] == 1
    assert snapshot["in_flight"] == 0


@pytest.mark.django_db
def test_a_j3_scenario_counts_once_however_it_failed(organization, user, workspace):
    _generated_scenario(organization, user, workspace, "Failed", ["Failed", "Failed"])
    _generated_scenario(organization, user, workspace, "Error", [])
    _generated_scenario(organization, user, workspace, "Completed", ["Failed"])

    snapshot = drain.collect("j3", [str(organization.id)], _DatabaseFetch())

    assert snapshot["total_terminal"] == 3
    assert snapshot["failed_count"] == 3


@pytest.mark.django_db
def test_a_j3_failed_column_does_not_count_when_it_is_deleted_or_not_the_scenarios(
    organization, user, workspace
):
    dataset = _dataset(organization, user)
    _seed_column(organization, user, workspace, "Failed", dataset, deleted=True)
    _seed_scenario(organization, user, workspace, "Completed", dataset)
    # Another dataset's failed column is another scenario's problem.
    _generated_scenario(organization, user, workspace, "Completed", [])
    _seed_column(organization, user, workspace, "Failed")
    # A scenario with no dataset has no columns to read.
    _seed_scenario(organization, user, workspace, "Completed")

    snapshot = drain.collect("j3", [str(organization.id)], _DatabaseFetch())

    assert snapshot["total_terminal"] == 3
    assert snapshot["failed_count"] == 0


@pytest.mark.django_db
def test_a_j3_scenario_still_running_is_not_yet_a_failure(
    organization, user, workspace
):
    _generated_scenario(organization, user, workspace, "Running", ["Failed"])

    snapshot = drain.collect("j3", [str(organization.id)], _DatabaseFetch())

    assert snapshot["failed_count"] == 0
    assert snapshot["total_terminal"] == 0
    # The scenario is in flight; its failed column is a finished column.
    assert snapshot["in_flight"] == 1


@pytest.mark.django_db
@pytest.mark.parametrize("state", ["expired", "released"])
def test_a_control_chat_lease_that_ended_normally_is_not_reaped(
    state, organization, workspace
):
    """Attempt cleanup ends a deleted chat's lease as expired. The state cannot tell that from a
    lease the sweeper reaped, so it must not feed the reaped rate."""
    _control_chat_lease(organization, workspace, state)

    snapshot = drain.collect("j1", [str(organization.id)], _DatabaseFetch())

    assert snapshot["reaped_count"] == 0
    assert snapshot["in_flight"] == 0


@pytest.mark.django_db
def test_a_j1_superseded_attempt_and_a_requeued_job_are_still_reaped(
    organization, workspace
):
    first = _hosted_job(organization, workspace, attempt_number=2)
    _hosted_attempt(first, state="superseded", number=1)
    _hosted_attempt(first, state="completed", number=2)
    _hosted_job(organization, workspace, attempt_number=1)

    snapshot = drain.collect("j1", [str(organization.id)], _DatabaseFetch())

    assert snapshot["reaped_count"] == 2
    assert snapshot["total_terminal"] == 2
