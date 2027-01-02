"""Dashboard numbers for a caller that types its query: MCP and the in-app agent."""

import json
import re
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
import yaml
from django.db import connection
from rest_framework.response import Response

import mcp_server
from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import GeneratedToolRegistry
from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.services.dashboard_metrics_catalog import build_metrics_catalog
from tracer.utils.agent_wait import MAX_WAITING_CALLS, place_to_wait
from tracer.views import dashboard as view

pytestmark = pytest.mark.django_db
WEEK = {"preset": "7D"}


def system(name, **extra):
    return {"name": name, "type": "system_metric", **extra}


def query(*metrics, **extra):
    return {"time_range": WEEK, "metrics": list(metrics), **extra}


def filter_on(column_id, **config):
    return {
        "column_id": column_id,
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "x",
            **config,
        },
    }


@pytest.fixture
def call(user, workspace):
    registry = GeneratedToolRegistry.from_manifest()
    context = MCPRequestContext(user, user.organization, workspace)

    def run(tool, arguments):
        return DjangoAPIExecutor().execute_sync(registry.get(tool), arguments, context)

    return run


@pytest.fixture
def answers():
    """Replace the ClickHouse read; the calls it got are in ``.call_args_list``."""
    done = {"metrics": [], "query_status": "complete"}
    with patch.object(
        view.DashboardWidgetViewSet,
        "_execute_ch_query_config_inner",
        side_effect=lambda *_args, **_kwargs: Response({"result": dict(done)}),
    ) as read:
        yield read


@pytest.fixture
def board(user, workspace):
    return Dashboard.objects.create(
        workspace=workspace, name="Costs", created_by=user, updated_by=user
    )


def refused(call, arguments):
    with pytest.raises(APIExecutionError) as error:
        call("query_dashboard_metrics", arguments)
    assert error.value.status_code == 400
    return str(error.value)


# The guide ------------------------------------------------------------------


def guide_examples():
    """Every JSON example in the guide, as (tool, input, value)."""
    path = Path(mcp_server.__file__).parent / "catalog" / "guide" / "dashboards.yaml"
    decoder = json.JSONDecoder()
    for tool, entry in yaml.safe_load(path.read_text()).items():
        for name, text in entry.get("params", {}).items():
            end = 0
            for start in (match.start() for match in re.finditer(r"[\[{]", text)):
                if start >= end:
                    value, end = decoder.raw_decode(text, start)
                    yield tool, name, value


def test_every_guide_example_is_accepted(call, answers, board):
    widget = {"dashboard_pk": str(board.id), "name": "Example"}
    seen = []
    for tool, name, value in guide_examples():
        seen.append((tool, name))
        if tool == "query_dashboard_metrics":
            value = [value] if name in ("metrics", "filters") else value
            call(tool, {**query(system("cost")), name: value})
        elif tool == "create_dashboard_widget":
            call(tool, {**widget, "query_config": query(system("cost")), name: value})
        else:
            saved = DashboardWidget.objects.filter(dashboard=board).first()
            call(tool, {**widget, "id": str(saved.id), name: value})
    assert len(seen) == 9, seen


# Names ----------------------------------------------------------------------


def test_every_catalog_name_is_accepted(workspace):
    """No name that list_dashboard_metrics returns may be refused in a query."""
    entries = build_metrics_catalog(
        workspace, category="system_metric", include_custom_attributes=False
    )
    assert {"traces", "datasets", "simulation", "all"} == {e["source"] for e in entries}
    for entry in entries:
        name, source = entry["name"], entry["source"]
        by_eval = {"name": "0" * 8, "type": "eval_metric", "property_id": "x"}
        base = {
            "traces": system("cost"),
            "all": by_eval,
            "datasets": system("row_count", source="datasets"),
            "simulation": system("call_count", source="simulation"),
        }[source]
        value = str(uuid4()) if name == "project" else "x"
        item = filter_on(name, col_type="SYSTEM_METRIC", filter_value=value)
        item["source"] = source
        if entry["type"] == "number":
            config = query(system(name, source=source))
        elif name in ("has_eval", "has_annotation"):
            config = query(base, filters=[item])
        else:
            config = query(
                base, filters=[item], breakdowns=[{"name": name, "source": source}]
            )
        assert view._mcp_dashboard_query_error(config, workspace) is None, entry


@pytest.mark.parametrize(
    "metric",
    [
        system("Latency"),
        system("Session Count", id="session_count"),
        system("row_count", source="datasets"),
        system("call_count", source="simulation"),
        system("trace_count", source="all"),
        {"name": "Tier", "type": "custom_attribute", "attribute_key": "customer.tier"},
    ],
)
def test_a_metric_the_builders_can_read_is_run(call, answers, metric):
    assert call("query_dashboard_metrics", query(metric))["query_status"] == "complete"
    assert answers.call_count == 1


@pytest.mark.parametrize(
    "arguments, expected",
    [
        (query(system("latncy")), "Closest valid names: latency"),
        (query(system("row_count")), '"source": "datasets"'),
        (query(system("latency", id="m1")), "Leave id out"),
        (query(system("latency", id="cost")), "two different metrics"),
        (query(system("latency", source="simulation")), "of source 'traces'"),
        (
            query({"name": "customer.tier", "type": "custom_attribute"}),
            "needs attribute_key",
        ),
        (
            query({"name": "No such eval", "type": "eval_metric"}),
            "Unknown eval 'No such eval'",
        ),
        (
            query(system("cost"), breakdowns=[{"name": "modle"}]),
            "Unknown breakdown name 'modle'. Closest valid names: model",
        ),
        (
            query(system("cost"), breakdowns=[{"name": "customer.tier"}]),
            "send type custom_attribute",
        ),
        (
            query(
                system("cost"), filters=[filter_on("modle", col_type="SYSTEM_METRIC")]
            ),
            "Unknown filter name 'modle'. Closest valid names: model",
        ),
        (
            query(system("cost"), filters=[filter_on("customer.tier")]),
            "missing col_type",
        ),
    ],
)
def test_a_name_that_would_be_misread_is_refused(call, answers, arguments, expected):
    assert expected in refused(call, arguments)
    assert not answers.called


def test_a_filter_without_col_type_still_reads_a_built_in_name(call, answers):
    call("query_dashboard_metrics", query(system("cost"), filters=[filter_on("model")]))
    assert answers.call_count == 1


def test_another_organizations_eval_name_is_unknown(call, answers, db):
    from accounts.models.organization import Organization
    from model_hub.models.evals_metric import EvalTemplate

    other = Organization.objects.create(name="Other organization")
    EvalTemplate.no_workspace_objects.create(name="Secret eval", organization=other)
    message = refused(call, query({"name": "Secret eval", "type": "eval_metric"}))
    assert message.startswith("Unknown eval 'Secret eval'")


def test_the_web_app_keeps_its_lenient_names(auth_client, answers):
    response = auth_client.post(
        "/tracer/dashboard/query/", query(system("latncy")), format="json"
    )
    assert response.status_code == 200, response.data
    assert answers.call_count == 1


@pytest.mark.parametrize("value", ["prod-support", [str(uuid4()), "prod-support"]])
def test_a_project_filter_needs_ids(call, auth_client, answers, value):
    """Rows hold the ID of their project, so a name would match none of them."""

    def config(value):
        item = filter_on("project", col_type="SYSTEM_METRIC", filter_value=value)
        return query(system("cost", filters=[item]))

    message = refused(call, config(value))
    assert "'prod-support'" in message
    assert "list_projects" in message and "project_ids" in message
    assert not answers.called

    call("query_dashboard_metrics", config(str(uuid4())))
    response = auth_client.post(
        "/tracer/dashboard/query/", config(value), format="json"
    )
    assert response.status_code == 200, response.data
    assert answers.call_count == 2


# Cost by attribute ----------------------------------------------------------

PLAN = "customer.plan"
BY_PLAN = {"breakdowns": [{"name": PLAN, "type": "custom_attribute"}]}
ONLY_PLAN = {"filters": [filter_on(PLAN, col_type="SPAN_ATTRIBUTE")]}


@pytest.mark.parametrize(
    "config, told",
    [
        (query(system("cost"), **BY_PLAN), True),
        (query(system("Tokens"), **ONLY_PLAN), True),
        (query(system("latency"), system("input_tokens", **ONLY_PLAN)), True),
        (query(system("cost"), group_by={"type": "attribute", "key": PLAN}), True),
        (query(system("latency"), **BY_PLAN), False),
        (query(system("latency", **ONLY_PLAN), system("cost")), False),
        (query(system("cost"), breakdowns=[{"name": "model"}]), False),
    ],
)
def test_cost_by_attribute_says_which_spans_it_covers(
    call, auth_client, answers, board, config, told
):
    widget = DashboardWidget.objects.create(
        dashboard=board, name="Cost", query_config=config
    )
    ids = {"dashboard_pk": str(board.id), "id": str(widget.id)}
    for result in (
        call("query_dashboard_metrics", config),
        call("query_dashboard_widget", ids),
    ):
        message = result.get("message", "")
        assert ("only spans that carry" in message) is told
        assert ("run_sql" in message and PLAN in message) is told

    response = auth_client.post("/tracer/dashboard/query/", config, format="json")
    assert "message" not in response.data["result"]


# Waiting --------------------------------------------------------------------


def pending():
    return Response(
        {"result": {"metrics": [], "query_status": "pending", "query_refreshing": True}}
    )


def complete():
    return Response(
        {"result": {"metrics": [{"name": "cost"}], "query_status": "complete"}}
    )


@pytest.mark.django_db(transaction=True)
def test_a_pending_query_is_waited_for_with_nothing_held(call, answers):
    answers.side_effect = [pending(), pending(), complete()]
    held = []

    def look(_seconds):
        held.append((connection.in_atomic_block, connection.connection))

    with patch.object(view, "sleep", side_effect=look):
        result = call(
            "query_dashboard_metrics", {**query(system("cost")), "refresh": True}
        )

    assert result["query_status"] == "complete" and "message" not in result
    # Between looks: no open transaction and no open connection.
    assert held == [(False, None), (False, None)]
    first, *looks = [item.kwargs for item in answers.call_args_list]
    assert first["refresh"] is True and not first.get("_poll_only")
    assert all(item["_poll_only"] and not item.get("refresh") for item in looks)
    # Each look has its own time limit; the first read may have used all of its own.
    deadlines = {id(item["_read_deadline"]) for item in (first, *looks)}
    assert len(deadlines) == 3


def test_a_query_that_stays_pending_says_what_to_repeat(call, answers):
    answers.side_effect = lambda *_args, **_kwargs: pending()
    with (
        patch.object(view, "sleep"),
        patch.object(view, "MCP_PENDING_WAIT_SECONDS", 0.2),
    ):
        result = call("query_dashboard_metrics", query(system("cost")))
    assert result["query_status"] == "pending"
    assert "Repeat the same query_dashboard_metrics call" in result["message"]
    assert answers.call_count > 1


def test_a_pending_query_is_answered_at_once_when_enough_calls_wait(call, answers):
    answers.side_effect = lambda *_args, **_kwargs: pending()
    with ExitStack() as waiting, patch.object(view, "sleep") as sleep:
        for _ in range(MAX_WAITING_CALLS):
            assert waiting.enter_context(place_to_wait())
        result = call("query_dashboard_metrics", query(system("cost")))
    assert not sleep.called and answers.call_count == 1
    assert result["query_status"] == "pending"
    assert "Repeat the same query_dashboard_metrics call" in result["message"]


def test_the_web_app_gets_a_pending_answer_at_once(auth_client, answers):
    answers.side_effect = lambda *_args, **_kwargs: pending()
    with patch.object(view, "sleep") as sleep:
        response = auth_client.post(
            "/tracer/dashboard/query/", query(system("cost")), format="json"
        )
    assert response.data["result"]["query_status"] == "pending"
    assert "message" not in response.data["result"]
    assert answers.call_count == 1 and not sleep.called


@pytest.mark.parametrize(
    "state, status",
    [
        ({"query_refreshing": True, "query_refresh_failed": False}, "pending"),
        ({"query_refreshing": False, "query_refresh_failed": True}, "degraded"),
        ({"query_refreshing": False, "query_refresh_failed": False}, "degraded"),
    ],
)
def test_a_look_never_starts_a_failed_query_again(workspace, state, status):
    def snapshot(_namespace, _identity, **kwargs):
        assert kwargs["schedule_on_miss"] is False and kwargs["refresh"] is False
        return {**kwargs["pending_payload"], **state}

    with (
        patch.object(view, "read_or_schedule_exact_snapshot", side_effect=snapshot),
        patch.object(view, "V2AnalyticsQueryService") as clickhouse,
    ):
        response = view.DashboardWidgetViewSet()._execute_ch_query_config(
            query(system("cost")), workspace, _poll_only=True
        )
    assert response.data["result"]["query_status"] == status
    assert not clickhouse.called


def test_an_unfinished_query_is_not_reported_as_empty(call, answers):
    answers.side_effect = [
        pending(),
        Response({"result": {"metrics": [], "query_status": "degraded"}}),
    ]
    with patch.object(view, "sleep"):
        result = call("query_dashboard_metrics", query(system("cost")))
    assert "not an empty result" in result["message"]


# Widgets --------------------------------------------------------------------


def test_a_saved_widget_is_waited_for_too(call, answers, board):
    widget = DashboardWidget.objects.create(
        dashboard=board, name="Cost", query_config=query(system("cost"))
    )
    answers.side_effect = [pending(), complete()]
    with patch.object(view, "sleep") as sleep:
        result = call(
            "query_dashboard_widget",
            {"dashboard_pk": str(board.id), "id": str(widget.id)},
        )
    assert result["query_status"] == "complete" and sleep.call_count == 1


@pytest.mark.parametrize(
    "extra, expected",
    [
        ({}, "'query_config' is a required property"),
        ({"query_config": {}}, "query_config must include time_range"),
        ({"query_config": query(system("latncy"))}, "Closest valid names: latency"),
    ],
)
def test_a_widget_that_shows_nothing_is_refused(call, board, extra, expected):
    with pytest.raises(APIExecutionError) as error:
        call(
            "create_dashboard_widget",
            {"dashboard_pk": str(board.id), "name": "Cost", **extra},
        )
    assert error.value.status_code == 400
    assert expected in f"{error.value} {error.value.data}"
    assert not DashboardWidget.objects.filter(dashboard=board).exists()


def test_widgets_that_can_run_are_saved(call, board):
    created = call(
        "create_dashboard_widget",
        {
            "dashboard_pk": str(board.id),
            "name": "Rows",
            "query_config": query(
                system("row_count", source="datasets", aggregation="count"),
                workflow="dataset",
            ),
            "chart_config": {"chart_type": "line"},
        },
    )
    target = {"dashboard_pk": str(board.id), "id": created["id"]}
    # A new title alone leaves the query out.
    assert call("update_dashboard_widget", {**target, "name": "Size"})["name"] == "Size"
    # The Insights view of a widget has no metrics and is sent back as it was read.
    topics = {"source": "topics", "view": "map", "project_id": None, "params": {}}
    saved = call(
        "update_dashboard_widget",
        {**target, "query_config": topics, "chart_config": {"chart_type": "topics"}},
    )
    assert saved["query_config"] == topics


def test_the_web_app_may_still_save_an_empty_widget(auth_client, board):
    response = auth_client.post(
        f"/tracer/dashboard/{board.id}/widgets/", {"name": "New"}, format="json"
    )
    assert response.status_code == 200, response.data


# Catalog --------------------------------------------------------------------


def test_the_metric_list_is_paged_for_mcp_only(call, auth_client):
    listed = call("list_dashboard_metrics", {"exclude_custom_attributes": True})
    assert listed["page"] == 1 and listed["total"] >= len(listed["metrics"])
    web = auth_client.get(
        "/tracer/dashboard/metrics/", {"exclude_custom_attributes": True}
    )
    assert set(web.data["result"]) == {"metrics"}


def test_pending_is_only_a_query_without_values():
    def answer(**result):
        return SimpleNamespace(data={"result": result})

    assert view._dashboard_pending(answer(query_status="pending", metrics=[]))
    assert not view._dashboard_pending(answer(query_status="complete", metrics=[]))
    assert not view._dashboard_pending(SimpleNamespace(data={"result": "text"}))
    assert not view._dashboard_pending(SimpleNamespace(data=None))
