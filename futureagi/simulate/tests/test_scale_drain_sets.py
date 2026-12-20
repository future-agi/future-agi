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
