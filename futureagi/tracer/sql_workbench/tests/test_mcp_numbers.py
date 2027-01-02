"""run_sql for a model: the rows in one call, and errors that name the way out."""

import re
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from clickhouse_driver.errors import ServerException
from django.db import connection
from django.utils import timezone

import mcp_server
from mcp_server.api_executor import APIExecutionError, DjangoAPIExecutor
from mcp_server.generated_registry import GeneratedToolRegistry
from tracer.models.sql_query import SQLExecution
from tracer.services.clickhouse.client import get_clickhouse_client
from tracer.sql_workbench import errors, service
from tracer.sql_workbench.catalog import COLUMNS, DESCRIPTIONS
from tracer.sql_workbench.compiler import UnsafeQuery, validate
from tracer.sql_workbench.examples import EXAMPLES
from tracer.sql_workbench.tests.test_mcp_sql import context_for
from tracer.sql_workbench.tests.test_permissions import tenants as _tenant_fixture
from tracer.utils.agent_wait import MAX_WAITING_CALLS, place_to_wait
from tracer.views import sql_query as view

# The guide ------------------------------------------------------------------


def test_the_guide_names_real_tables_and_columns():
    """What a model reads about run_sql has to compile, or its first try fails."""
    path = Path(mcp_server.__file__).parent / "catalog" / "guide" / "sql.yaml"
    text = yaml.safe_load(path.read_text())["run_sql"]["params"]["sql"]
    tables = re.findall(r"(\w+) \(([a-z_, ]+)\)", text)
    assert [name for name, _ in tables] == ["spans", "eval_results"]
    for name, columns in tables:
        assert set(columns.split(", ")) <= set(COLUMNS[name])
    by_attribute, example = text.split("Example by attribute: ")[1].split(
        ". Or by model: "
    )
    assert validate(by_attribute) and validate(example)
    assert validate(
        "SELECT s.attrs_string['plan_tier'] AS plan_tier, avg(e.passed) AS pass_rate "
        "FROM spans AS s INNER JOIN eval_results AS e ON s.id = e.span_id "
        "GROUP BY plan_tier"
    )


def test_the_attribute_example_counts_spans_without_the_attribute():
    """The attribute is on the root span and the cost on the model spans."""
    path = Path(mcp_server.__file__).parent / "catalog" / "guide" / "sql.yaml"
    text = yaml.safe_load(path.read_text())["run_sql"]["params"]["sql"]
    sql = text.split("Example by attribute: ")[1].split(". Or by model: ")[0]
    rows = [
        ("t1", "map('plan_tier', 'pro')", 0),
        ("t1", "map()", 2),
        ("t1", "map()", 3),
        ("t2", "map('plan_tier', 'free')", 0),
        ("t2", "map()", 1),
    ]
    spans = " UNION ALL ".join(
        f"SELECT '{trace}' AS trace_id, CAST({attrs}, 'Map(String, String)') "
        f"AS attrs_string, toFloat64({cost}) AS cost"
        for trace, attrs, cost in rows
    )
    result = get_clickhouse_client().execute(f"WITH spans AS ({spans}) {sql}")
    assert [tuple(row) for row in result] == [("pro", 5.0), ("free", 1.0)]


def test_no_text_says_first_seen_dates_a_session_or_user():
    """The writers set first_seen again with every batch they store, so the
    sessions and users tables do not answer who was active, or new, in a window."""
    guide = Path(mcp_server.__file__).parent / "catalog" / "guide" / "sql.yaml"
    start = yaml.safe_load(guide.read_text())["run_sql"]["params"]["start"]
    for text, column in (
        (DESCRIPTIONS["sessions"], "session_id"),
        (DESCRIPTIONS["users"], "user_id"),
        (start, "session_id or user_id"),
        *((example.description, "") for example in EXAMPLES),
    ):
        assert "first seen" not in text
        assert column in text


# Error texts ----------------------------------------------------------------


@pytest.mark.parametrize(
    "dataset, expected",
    [
        ("spanz", "Unknown dataset: spanz. Closest valid datasets: spans."),
        ("logs", "Valid datasets: spans, traces, sessions, users, eval_results"),
    ],
)
def test_an_unknown_dataset_names_valid_ones(dataset, expected):
    with pytest.raises(UnsafeQuery) as error:
        validate(f"SELECT count() FROM {dataset}")
    assert expected in str(error.value)


def message(code, text, sql):
    return errors.user_message(ServerException(text, code=code), sql)


def unknown(name, sql):
    return message(47, f"Unknown expression identifier `{name}` in scope SELECT", sql)


def test_an_unknown_column_names_columns_of_the_queried_dataset_only():
    text = unknown("latncy_ms", "SELECT latncy_ms FROM spans")
    assert "`latncy_ms`" in text and text.endswith("Closest valid columns: latency_ms.")


def test_a_column_of_another_dataset_is_not_called_valid_here():
    text = unknown("external_id", "SELECT external_id FROM spans")
    assert "Closest valid columns: external_id" not in text
    assert text.endswith("`external_id` is a column of traces, sessions, users.")


def test_a_name_close_to_nothing_lists_the_columns():
    text = unknown("duration", "SELECT duration FROM spans")
    assert (
        "Columns of spans: attrs_bool, attrs_number, attrs_string, cost, end_time"
        in text
    )
    assert "status_message" in text and "tags" in text
    assert len(text) <= SQLExecution._meta.get_field("error").max_length


def test_unknown_column_shortens_prefix_and_omits_list_when_needed():
    name = "totally_unknown_field_name"
    shortened = unknown(name, f"SELECT {name} FROM spans")
    prefix = f"Unknown column or alias `{name}`. Columns of spans: "
    assert shortened.startswith(prefix)
    assert "Check its spelling" not in shortened
    assert len(shortened) <= SQLExecution._meta.get_field("error").max_length

    joined = unknown(
        name,
        f"SELECT {name} FROM spans JOIN traces ON spans.trace_id = traces.id "
        "JOIN eval_results ON spans.id = eval_results.span_id",
    )
    assert "Columns of " not in joined
    assert len(joined) <= SQLExecution._meta.get_field("error").max_length


def test_spans_catalog_exposes_status_message_tags_and_attrs_bool():
    from tracer.sql_workbench.catalog import DESCRIPTIONS

    assert COLUMNS["spans"]["status_message"] == "String"
    assert COLUMNS["spans"]["tags"] == "String"
    assert COLUMNS["spans"]["attrs_bool"] == "Map(String, UInt8)"
    assert "attrs_bool" in DESCRIPTIONS["spans"]
    assert "status_message" in DESCRIPTIONS["spans"]
    assert "tags" in DESCRIPTIONS["spans"]
    assert validate(
        "SELECT status_message, tags, attrs_bool['booked'] "
        "FROM spans WHERE mapContains(attrs_bool, 'booked') AND status_message != ''"
    )


def test_a_known_column_lost_on_the_way_is_not_called_unknown():
    text = unknown("model", "WITH a AS (SELECT name FROM spans) SELECT model FROM a")
    assert text.startswith("Column `model` is not available at that point")


def test_an_unknown_function_says_that_case_matters():
    text = message(
        46,
        "Function with name `uniqexact` does not exist",
        "SELECT uniqexact(id) FROM spans",
    )
    assert "`uniqexact`" in text and "case-sensitive, for example uniqExact" in text
    # The catalog has no list of functions to look in.
    assert "listed in the catalog" not in text


# The text ClickHouse 25.3 sends, without quotes around the column.
UNGROUPED = "Column spans.{} is not under aggregate function and not in GROUP BY keys."


def test_an_alias_that_hides_a_column_is_named_as_the_cause():
    sql = "SELECT model, sum(cost) AS cost FROM spans GROUP BY model ORDER BY cost"
    text = message(215, UNGROUPED.format("cost"), sql)
    assert "`cost` is both a column and the name given to a result" in text
    assert "total_cost" in text


def test_an_ungrouped_column_is_named():
    sql = "SELECT model, latency_ms AS latency_ms, count() FROM spans GROUP BY model"
    text = message(215, UNGROUPED.format("latency_ms"), sql)
    assert text.startswith("`latency_ms` must be in GROUP BY")


def test_a_join_of_text_and_uuid_trace_ids_says_how_to_cast():
    fault = "There is no supertype for types String, UUID"
    join = "SELECT count() FROM spans AS s JOIN eval_results AS e ON s.trace_id = e.trace_id"
    assert "toString(trace_id) in a CTE" in message(386, fault, join)
    other = message(386, fault, "SELECT count() FROM spans WHERE name = 3")
    assert "incompatible types" in other and "CTE" not in other


@pytest.mark.parametrize("code", [47, 215, 386])
def test_error_texts_never_show_a_name_the_user_did_not_type(code):
    text = message(code, "Column `org_secret` of trace_sessions", "SELECT x FROM spans")
    assert "org_secret" not in text and "trace_sessions" not in text


# run_sql --------------------------------------------------------------------

ROWS = {
    "columns": [{"name": "n", "type": "UInt64"}],
    "rows": [[3]],
    "row_count": 1,
    "result_bytes": 40,
    "elapsed_ms": 2,
    "truncated": False,
}


@pytest.fixture
def tenants(monkeypatch):
    return _tenant_fixture.__wrapped__(monkeypatch)


@pytest.fixture
def run_sql(tenants):
    now = timezone.now()
    context = context_for(tenants[0])

    def run():
        with (
            patch.object(service, "connection_config"),
            # The job stays queued, as when the worker has not picked it up yet.
            patch("tracer.sql_workbench.tasks.execute_sql.apply_async"),
        ):
            return DjangoAPIExecutor().execute_sync(
                GeneratedToolRegistry.from_manifest().get("run_sql"),
                {
                    "project_id": str(tenants[0][1].id),
                    "sql": "SELECT count() AS n FROM spans",
                    "start": (now - timedelta(hours=1)).isoformat(),
                    "end": now.isoformat(),
                },
                context,
            )

    return run


def worker(**outcome):
    """A sleep during which the worker finishes; it records what was held."""
    held = []

    def sleep(_seconds):
        held.append((connection.in_atomic_block, connection.connection))
        if len(held) == 2:
            SQLExecution.objects.update(finished_at=timezone.now(), **outcome)

    return held, patch.object(view, "sleep", side_effect=sleep)


@pytest.mark.django_db(transaction=True)
def test_run_sql_answers_with_the_rows_and_holds_nothing_while_it_waits(run_sql):
    held, sleeping = worker(state="succeeded", result=ROWS)
    with sleeping:
        answer = run_sql()
    assert answer["state"] == "succeeded" and answer["error"] == ""
    assert answer["result"]["rows"] == [[3]]
    # No transaction and no open connection at any wait.
    assert held == [(False, None), (False, None)]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("state, error", [("failed", "Bad query."), ("cancelled", "")])
def test_run_sql_stops_waiting_for_a_job_that_ended_without_rows(run_sql, state, error):
    held, sleeping = worker(state=state, error=error)
    with sleeping:
        answer = run_sql()
    assert (answer["state"], answer["error"]) == (state, error)
    assert len(held) == 2


@pytest.mark.django_db(transaction=True)
def test_run_sql_stops_when_access_is_taken_away(run_sql, tenants):
    from accounts.models.organization_membership import OrganizationMembership

    members = OrganizationMembership.no_workspace_objects.filter(
        user_id=tenants[0][0].user_id
    )
    with (
        patch.object(
            view, "sleep", side_effect=lambda _: members.update(is_active=False)
        ),
        pytest.raises(APIExecutionError) as error,
    ):
        run_sql()
    assert error.value.status_code == 403


@pytest.mark.django_db(transaction=True)
def test_run_sql_that_outlasts_the_wait_says_what_to_call(run_sql):
    with patch.object(view, "sleep"), patch.object(view, "MCP_WAIT_SECONDS", 0.2):
        answer = run_sql()
    assert answer["state"] == "queued" and answer["result"] == {}
    assert f"call get_sql_result with id {answer['id']}" in answer["error"]


@pytest.mark.django_db(transaction=True)
def test_run_sql_answers_with_the_job_at_once_when_enough_calls_wait(run_sql):
    with ExitStack() as waiting, patch.object(view, "sleep") as sleep:
        for _ in range(MAX_WAITING_CALLS):
            assert waiting.enter_context(place_to_wait())
        answer = run_sql()
        assert not sleep.called
    assert answer["state"] == "queued" and answer["result"] == {}
    assert f"call get_sql_result with id {answer['id']}" in answer["error"]


@pytest.mark.django_db(transaction=True)
def test_run_sql_gives_its_place_back_after_each_wait(run_sql):
    with patch.object(view, "sleep"), patch.object(view, "MCP_WAIT_SECONDS", 0.05):
        run_sql()
    with ExitStack() as waiting:
        assert all(
            waiting.enter_context(place_to_wait()) for _ in range(MAX_WAITING_CALLS)
        )
        assert not waiting.enter_context(place_to_wait())


@pytest.mark.django_db
def test_run_sql_does_not_wait_inside_a_transaction(run_sql):
    # The job is sent when the transaction commits, so waiting could never end.
    with patch.object(view, "sleep") as sleep:
        assert run_sql()["state"] == "queued"
    assert not sleep.called


@pytest.mark.django_db(transaction=True)
def test_the_web_app_still_gets_the_job_at_once(tenants):
    from rest_framework.test import APIRequestFactory, force_authenticate

    actor, project, user = tenants[0]
    context = context_for(tenants[0])
    now = timezone.now()
    request = APIRequestFactory().post(
        "/tracer/sql-queries/run/",
        {
            "project_id": str(project.id),
            "sql": "SELECT count() AS n FROM spans",
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": now.isoformat(),
        },
        format="json",
    )
    request.organization, request.workspace = context.organization, context.workspace
    force_authenticate(request, user)
    with (
        patch.object(service, "connection_config"),
        patch("tracer.sql_workbench.tasks.execute_sql.apply_async"),
        patch.object(view, "sleep") as sleep,
    ):
        response = view.SQLQueryViewSet.as_view({"post": "run"})(request)
    assert response.status_code == 202, response.data
    assert response.data["state"] == "queued" and response.data["error"] == ""
    assert not sleep.called
