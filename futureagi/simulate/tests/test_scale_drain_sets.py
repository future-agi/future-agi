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
    if connection.vendor != "postgresql":
        pytest.skip("the drain queries are written for PostgreSQL")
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


def _seed_scenario(org, user, workspace, value):
    from simulate.models import Scenarios

    return Scenarios.objects.create(
        name="Scale scenario",
        source="test",
        organization=org,
        workspace=workspace,
        status=value,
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


def _seed_column(org, user, workspace, value, dataset=None):
    from model_hub.models.choices import DataTypeChoices, SourceChoices
    from model_hub.models.develop_dataset import Column

    return Column.objects.create(
        name="Scale column",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
        dataset=dataset or _dataset(org, user),
        status=value,
    )


SEEDERS = {
    "TestExecution.status": _seed_test_execution("status"),
    "TestExecution.eval_explanation_summary_status": _seed_test_execution(
        "eval_explanation_summary_status"
    ),
    "CallExecution.status": _seed_call_execution,
    "Scenarios.status": _seed_scenario,
    "Column.status": _seed_column,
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
