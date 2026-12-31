"""What may be saved, pinned and reused, through the API and the service."""

import io
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.models.sql_query import SavedSQLQuery, SQLExecution
from tracer.sql_workbench import service
from tracer.sql_workbench.catalog import COMMANDS_NOT_FILLED, CatalogUnavailable
from tracer.sql_workbench.examples import examples
from tracer.sql_workbench.tests.test_permissions import (
    api_request,
    create_job,
    tenants,  # noqa: F401 - a fixture
)
from tracer.views.sql_query import SavedSQLQueryViewSet, SQLQueryViewSet

pytestmark = pytest.mark.django_db

TRACE = str(uuid4())
SELECT = "SELECT trace_id FROM spans WHERE TRAJECTORY 'LLM -> TOOL'"
DIAGNOSTICS = [
    "CLUSTER FAILURES K = 5",
    "cluster spans k = 2 where latency_ms > 5",
    f"SHOW TREE '{TRACE}'",
    f"DIFF TRAJECTORIES '{TRACE}' VS '{uuid4()}'",
]
PATH = "/tracer/saved-sql-query/"


@pytest.fixture
def board(tenants):  # noqa: F811
    (actor, project, user), _ = tenants
    dashboard = Dashboard.no_workspace_objects.create(
        workspace_id=actor.workspace_id, name="team", created_by_id=actor.user_id
    )

    def save(sql, dialect="atql"):
        body = {
            "project_id": str(project.id),
            "name": "q",
            "sql": sql,
            "dialect": dialect,
            "visibility": "project",
            "chart": {"type": "table"},
        }
        response = SavedSQLQueryViewSet.as_view({"post": "create"})(
            api_request(actor, user, "post", PATH, body)
        )
        return response

    def pin(saved_id):
        return SavedSQLQueryViewSet.as_view({"post": "add_widget"})(
            api_request(
                actor,
                user,
                "post",
                f"{PATH}{saved_id}/add-widget/",
                {"project_id": str(project.id), "dashboard_id": str(dashboard.id)},
            ),
            pk=str(saved_id),
        )

    def edit(saved_id, sql, dialect="atql", **more):
        body = {"project_id": str(project.id), "name": "q", "sql": sql, "dialect": dialect, **more}
        return SavedSQLQueryViewSet.as_view({"patch": "partial_update"})(
            api_request(actor, user, "patch", f"{PATH}{saved_id}/", body), pk=str(saved_id)
        )

    class Board:
        pass

    Board.save, Board.pin, Board.edit = map(staticmethod, (save, pin, edit))
    Board.actor, Board.project, Board.user, Board.dashboard = actor, project, user, dashboard
    return Board


@pytest.mark.parametrize("command", DIAGNOSTICS)
def test_a_diagnostic_is_saved_and_never_pinned(board, command):
    saved = board.save(command)
    assert saved.status_code == 201
    response = board.pin(saved.data["id"])
    assert response.status_code == 400
    assert "dashboard" in str(response.data)
    assert not DashboardWidget.no_workspace_objects.filter(dashboard=board.dashboard).exists()


@pytest.mark.parametrize("command", DIAGNOSTICS)
def test_a_pinned_query_does_not_become_a_diagnostic(board, command):
    saved = board.save(SELECT).data
    assert board.pin(saved["id"]).status_code == 201
    response = board.edit(saved["id"], command)
    assert response.status_code == 400
    assert "on a dashboard" in str(response.data)
    row = SavedSQLQuery.no_workspace_objects.get(id=saved["id"])
    assert (row.sql, row.dialect) == (SELECT, "atql")
    # Another SELECT and another name are fine.
    assert board.edit(saved["id"], "SELECT trace_id FROM spans WHERE MATCHES 'x'").status_code == 200


def test_a_query_on_no_dashboard_may_become_a_diagnostic(board):
    saved = board.save(SELECT).data
    assert board.edit(saved["id"], DIAGNOSTICS[0]).status_code == 200
    # Also once its widget, or the widget's dashboard, is gone.
    saved = board.save(SELECT).data
    assert board.pin(saved["id"]).status_code == 201
    Dashboard.no_workspace_objects.filter(id=board.dashboard.id).update(deleted=True)
    assert board.edit(saved["id"], DIAGNOSTICS[2]).status_code == 200


def test_an_sql_query_is_pinned_and_changes_its_language_only_to_a_select(board):
    saved = board.save("SELECT count() FROM spans", "sql").data
    assert board.pin(saved["id"]).status_code == 201
    assert board.edit(saved["id"], DIAGNOSTICS[0]).status_code == 400
    assert board.edit(saved["id"], SELECT).status_code == 200


def test_the_voice_command_says_that_it_has_no_data(board):
    """Nothing writes voice sessions: "Trace not found" would blame the id."""
    message = COMMANDS_NOT_FILLED["ANALYZE VOICE"]
    response = board.save("ANALYZE VOICE 'session-1'")
    assert response.status_code == 503 and message in str(response.data)
    now = timezone.now()
    body = {
        "project_id": str(board.project.id),
        "sql": "ANALYZE VOICE 'session-1'",
        "dialect": "atql",
        "start": (now - timedelta(hours=1)).isoformat(),
        "end": now.isoformat(),
    }
    response = SQLQueryViewSet.as_view({"post": "run"})(
        api_request(board.actor, board.user, "post", "/tracer/sql-query/run/", body)
    )
    assert response.status_code == 503 and message in str(response.data)
    assert not SQLExecution.objects.filter(project=board.project).exists()
    assert not any("VOICE" in example["sql"] for example in examples())


def test_a_query_that_cannot_be_answered_is_not_saved_or_pinned(board):
    assert board.save("SELECT count() FROM eval_results", "sql").status_code == 503
    # One from before the rule.
    old = SavedSQLQuery.no_workspace_objects.create(
        project=board.project,
        created_by_id=board.actor.user_id,
        name="old",
        sql="SELECT count() FROM annotations",
        visibility="project",
        chart={},
        window_hours=24,
    )
    with pytest.raises(CatalogUnavailable):
        service.add_widget(board.actor, board.project.id, old.id, board.dashboard.id)


@pytest.mark.parametrize("action", ["run", "estimate", "save"])
def test_a_misspelt_column_is_a_bad_request(board, action):
    sql = "SELECT modle FROM spans"
    if action == "save":
        response = board.save(sql, "sql")
    else:
        now = timezone.now()
        body = {
            "project_id": str(board.project.id),
            "sql": sql,
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": now.isoformat(),
        }
        with patch("tracer.sql_workbench.service._estimate_allowed", return_value=True):
            response = SQLQueryViewSet.as_view({"post": action})(
                api_request(board.actor, board.user, "post", f"/tracer/sql-query/{action}/", body)
            )
    assert response.status_code == 400
    assert "Unknown column: modle. Did you mean model?" in str(response.data)


def test_two_patterns_that_differ_in_a_space_share_no_result(board, monkeypatch):
    now = timezone.now()

    def key(sql):
        scope = service.query_scope(board.actor, board.project, now - timedelta(hours=1), now, sql, "atql")
        return service.result_cache_key(board.actor, board.project, scope, sql, "atql")

    one = key("SELECT id FROM spans WHERE MATCHES 'a b'")
    assert one != key("SELECT id FROM spans WHERE MATCHES 'a  b'")
    assert one == key("  SELECT id FROM spans WHERE MATCHES 'a b'\n")


def test_the_downloads_have_the_times_as_they_are_shown(board):
    import pyarrow.parquet as pq

    at = "2026-12-30T01:00:00Z"
    result = {"columns": [{"name": "h", "type": "DateTime64(9, 'UTC')"}], "rows": [[at], [None]]}
    job = create_job(board.actor, board.project, state="succeeded", result=result)
    data, _ = service.export_result(board.actor, board.project.id, job.id, "csv")
    assert data.decode("utf-8-sig").splitlines()[1] == at
    data, _ = service.export_result(board.actor, board.project.id, job.id, "parquet")
    assert pq.read_table(io.BytesIO(data)).to_pydict() == {"h": [at, None]}
