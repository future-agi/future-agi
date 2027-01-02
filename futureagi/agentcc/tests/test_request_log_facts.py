"""Run, agent, step, error class, policy variant and category of a request log.

The entries are the ones the gateway posts to the log webhook
(api_contracts/gateway/examples/log-entry-v2.json and the budget refusal
fixture): stored by ingestion, read back through the console's endpoints.
"""

import csv
import io
from copy import deepcopy
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.generators import OpenAPISchemaGenerator
from rest_framework.routers import DefaultRouter

from accounts.models import Organization
from agentcc.models import AgentccRequestLog
from agentcc.services.log_ingestion import (
    _stored_payload_bytes,
    ingest_request_logs,
)
from agentcc.services.request_log_facts import FACTS_KEY, entry_facts
from agentcc.views.request_log import AgentccRequestLogViewSet

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

LOGS = "/agentcc/request-logs/"
RUNS = f"{LOGS}runs/"
AGENT = {
    "framework": "omega",
    "agent_id": "researcher",
    "agent_version": "3",
    "run_id": "run_R2",
    "parent_run_id": "run_R1",
    "root_run_id": "run_R1",
    "task_id": "task_17",
    "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    "workflow": "deep-research",
    "step": "act",
    "step_source": "header",
    "turn": 4,
    "env": "production",
    "budget_scope": "run_R1",
    "attempt_id": "att_88",
    "identity_source": "runtime_token",
    "alias_overridden": ["x-thread-id"],
}


def _entry(org, request_id, at, **fields):
    metadata = {"org_id": str(org.id), **fields.pop("metadata", {})}
    return {
        "request_id": request_id,
        "timestamp": at.isoformat(),
        "model": "gpt-4o",
        "resolved_model": "gpt-4o",
        "provider": "openrouter",
        "prompt_tokens": 20,
        "completion_tokens": 10,
        "total_tokens": 30,
        "status_code": 200,
        "latency_ms": 500,
        "is_stream": False,
        "is_error": False,
        "cache_hit": False,
        "fallback_used": False,
        "guardrail_triggered": False,
        "cost": 0.01,
        "generation_id": request_id,
        "metadata": metadata,
        **fields,
    }


def _refused(org, request_id, at, category, code, **fields):
    return _entry(
        org,
        request_id,
        at,
        status_code=429,
        is_error=True,
        cost=0,
        error_category=category,
        error_code=code,
        error_source="gateway",
        error_message=f"{code} for this key",
        **fields,
    )


def _denied_tool_call(org, event_id, at, run_id):
    return {
        "v": 1,
        "kind": "tool_call",
        "event_id": event_id,
        "org_id": str(org.id),
        "started_at": at.isoformat(),
        "server_id": "github",
        "tool": "create_issue",
        "outcome": "denied",
        "denied_by": "policy",
        "error_code": "tool_denied",
        "latency_ms": 5,
        "agent": {"run_id": run_id, "agent_id": "researcher", "step": "tool"},
    }


def _get(client, path=LOGS, **params):
    response = client.get(path, params)
    assert response.status_code == 200, response.content
    return response.json()


def _listed(client, path=LOGS, **params):
    return {row["request_id"] for row in _get(client, path, **params)["results"]}


@pytest.fixture
def now():
    return timezone.now().replace(microsecond=0)


def test_the_agent_context_is_answered_in_list_and_detail(
    auth_client, organization, now
):
    entry = _entry(
        organization,
        "req-agent",
        now,
        metadata={"team": "recall", "billing_mode": "managed"},
        agent=deepcopy(AGENT),
        routing={"policy_version": "v12", "policy_variant": "stable", "auto": True},
        attempts=[
            {"index": 1, "outcome": "error", "error_class": "rate_limited"},
            {"index": 2, "outcome": "error", "error_class": "rate_limited"},
            {"index": 3, "outcome": "success"},
        ],
    )
    assert ingest_request_logs([entry]) == 1

    [row] = _get(auth_client)["results"]
    assert row["agent_recorded"] is True
    assert {
        "agent_id": "researcher",
        "agent_run_id": "run_R2",
        "agent_parent_run_id": "run_R1",
        "agent_root_run_id": "run_R1",
        "agent_step": "act",
        "agent_workflow": "deep-research",
        "agent_env": "production",
        "agent_framework": "omega",
        "error_category": None,
        "error_source": None,
        "error_code": None,
        "error_classes": ["rate_limited"],
        "policy_variant": "stable",
        "billing_mode": "managed",
    }.items() <= row.items()
    # The stored block is answered as fields, not as one of the caller's.
    assert row["metadata"] == {
        "org_id": str(organization.id),
        "team": "recall",
        "billing_mode": "managed",
    }

    detail = _get(auth_client, f"{LOGS}{row['id']}/")["result"]
    assert detail["agent"] == {
        key: value
        for key, value in AGENT.items()
        if key not in ("attempt_id", "alias_overridden")
    }
    assert detail["routing"] == {
        "policy_version": "v12",
        "policy_variant": "stable",
        "auto_routed": True,
    }
    assert detail["agent_run_id"] == "run_R2"
    assert FACTS_KEY not in detail["metadata"]


def test_a_run_lists_only_its_own_requests(auth_client, organization, now):
    other_org = Organization.objects.create(name="Another organization")
    agent = {"agent_id": "planner", "step": "plan"}
    ingest_request_logs(
        [
            _entry(organization, "r1-a", now, agent={**agent, "run_id": "R1"}),
            _entry(
                organization,
                "r1-b",
                now - timedelta(days=90),
                agent={**agent, "run_id": "R1"},
            ),
            # Ids that hold the other, or name it as their parent or root.
            _entry(organization, "r10", now, agent={**agent, "run_id": "R10"}),
            _entry(
                organization,
                "child",
                now,
                agent={"run_id": "R2", "parent_run_id": "R1", "root_run_id": "R1"},
            ),
            _entry(organization, "no-run", now, agent=agent),
            _entry(organization, "plain", now),
            # What a caller writes in its own metadata is never the run.
            _entry(
                organization,
                "forged",
                now,
                metadata={FACTS_KEY: {"agent": {"run_id": "R1"}}, "run_id": "R1"},
            ),
            _entry(other_org, "theirs", now, agent={**agent, "run_id": "R1"}),
            _denied_tool_call(organization, "evt-r1", now, "R1"),
            _denied_tool_call(organization, "evt-r2", now, "R2"),
        ]
    )

    r1 = {"r1-a", "r1-b", "mcp_evt-r1"}
    assert _listed(auth_client, run_id="R1") == r1
    assert _listed(auth_client, f"{LOGS}search/", run_id="R1", q="gpt-4o") == {
        "r1-a",
        "r1-b",
    }
    assert _listed(auth_client, run_id="R1,R10") == r1 | {"r10"}
    assert _listed(auth_client, run_id="R1", step="tool") == {"mcp_evt-r1"}
    assert not _listed(auth_client, run_id="R3")
    # Not a run id at all is no request; an empty parameter is no filter.
    assert not _listed(auth_client, run_id=",")
    assert len(_listed(auth_client, run_id="", limit=50)) == 9

    export = auth_client.get(f"{LOGS}export/", {"export_format": "csv", "run_id": "R1"})
    lines = b"".join(export.streaming_content).decode()
    assert {row["request_id"] for row in csv.DictReader(io.StringIO(lines))} == r1


def test_a_run_is_read_within_its_own_period(auth_client, organization, now):
    """Without the bounds a short run's page could walk the whole history."""
    agent = {"run_id": "R1"}
    ingest_request_logs(
        [
            _entry(organization, "first", now - timedelta(hours=3), agent=agent),
            _entry(organization, "last", now - timedelta(hours=1), agent=agent),
        ]
    )
    with CaptureQueriesContext(connection) as queries:
        page = _get(auth_client, run_id="R1", ordering="started_at", limit=500)
    assert [row["request_id"] for row in page["results"]] == ["first", "last"]
    [rows] = [
        query["sql"]
        for query in queries
        if "LIMIT 2" in query["sql"] and "agentcc_request_log" in query["sql"]
    ]
    assert '"started_at" >= ' in rows and '"started_at" <= ' in rows
    # The two times are counted with the rows: alone, Postgres may look each up
    # by the same walk.
    [period] = [query["sql"] for query in queries if "MIN(" in query["sql"]]
    assert "COUNT(" in period


@pytest.fixture
def mixed(organization, now):
    def attempts(*classes):
        return [{"index": i, "error_class": c} for i, c in enumerate(classes, 1)]

    ingest_request_logs(
        [
            _entry(
                organization,
                "planned",
                now,
                agent={"agent_id": "planner", "step": "plan"},
                routing={"policy_variant": "stable"},
            ),
            _entry(
                organization,
                "failed-over",
                now,
                agent={"agent_id": "writer", "step": "act"},
                routing={"policy_variant": "candidate"},
                attempts=attempts("timeout", "upstream_5xx"),
            ),
            _entry(
                organization,
                "provider",
                now,
                status_code=502,
                is_error=True,
                error_category="provider",
                error_source="provider",
                error_message="upstream failed",
                attempts=attempts("upstream_5xx"),
            ),
            _refused(organization, "over-budget", now, "budget", "org_budget_exceeded"),
            _refused(
                organization, "too-fast", now, "rate_limit", "rate_limit_exceeded"
            ),
            # Its caller has a property of the same name, on a request that failed
            # for a reason the gateway gives no category.
            _entry(
                organization,
                "bad-request",
                now,
                status_code=400,
                is_error=True,
                error_source="gateway",
                error_code="invalid_request",
                metadata={"error_category": "budget"},
            ),
            _denied_tool_call(organization, "evt-1", now, ""),
        ]
    )


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"agent_id": "planner"}, {"planned"}),
        ({"agent_id": "planner,writer"}, {"planned", "failed-over"}),
        ({"step": "act,plan"}, {"planned", "failed-over"}),
        ({"step": "act", "agent_id": "planner"}, set()),
        ({"policy_variant": "candidate"}, {"failed-over"}),
        ({"error_class": "upstream_5xx"}, {"failed-over", "provider"}),
        ({"error_class": "timeout,network"}, {"failed-over"}),
        ({"error_category": "budget"}, {"over-budget"}),
        (
            {"error_category": "budget,rate_limit,denied"},
            {"over-budget", "too-fast", "mcp_evt-1"},
        ),
        ({"error_category": "provider"}, {"provider"}),
    ],
)
def test_each_filter_lists_what_it_names(auth_client, mixed, now, params, expected):
    window = {"started_after": (now - timedelta(hours=1)).isoformat()}
    assert _listed(auth_client, **params, **window) == expected
    late = {"started_after": (now + timedelta(hours=1)).isoformat()}
    assert _listed(auth_client, **params, **late) == set()


@pytest.mark.parametrize(
    "params",
    [
        {"agent_id": "planner"},
        {"step": "plan"},
        {"policy_variant": "stable"},
        {"error_class": "timeout"},
        {"error_category": "provider"},
        {"error_category": "denied,budget"},
        {"agent_id": "planner", "error_category": "denied"},
    ],
)
def test_a_filter_many_requests_share_needs_a_start_time(auth_client, mixed, params):
    for path in ("", "search/", "export/", "sessions/"):
        response = auth_client.get(f"{LOGS}{path}", {"q": "gpt", **params})
        assert response.status_code == 400, path
        assert "started_after" in str(response.json())
    # A run bounds the read by itself, and so does the volume strip's window.
    assert _listed(auth_client, run_id="R-none", **params) == set()
    assert auth_client.get(f"{LOGS}volume/", params).status_code == 200


def test_refused_tool_calls_are_listed_without_a_start_time(auth_client, mixed):
    [row] = _get(auth_client, error_category="denied")["results"]
    assert row["request_id"] == "mcp_evt-1"
    assert (row["error_category"], row["error_code"], row["error_source"]) == (
        "denied",
        "tool_denied",
        "gateway",
    )


def test_a_refusal_says_who_refused_it(auth_client, mixed):
    rows = {row["request_id"]: row for row in _get(auth_client, limit=50)["results"]}
    assert rows["over-budget"]["error_category"] == "budget"
    assert rows["over-budget"]["error_code"] == "org_budget_exceeded"
    # The caller keeps its own property, which is not read as the gateway's.
    assert rows["bad-request"]["error_category"] is None
    assert rows["bad-request"]["error_code"] == "invalid_request"
    assert rows["bad-request"]["metadata"]["error_category"] == "budget"


def test_rows_stored_before_say_that_the_agent_was_not_recorded(
    auth_client, organization, now
):
    """v1.68.0 kept only the metadata, with the gateway's agent_tagged mark."""
    for request_id, metadata in {
        "old-agent": {"agent_tagged": "true", "auth_key_id": "key-1"},
        "old-plain": {"auth_key_id": "key-1"},
        "old-empty": {},
    }.items():
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id=request_id,
            started_at=now,
            model="gpt-4o",
            status_code=200,
            metadata=metadata,
        )
    rows = {row["request_id"]: row for row in _get(auth_client)["results"]}
    assert rows["old-agent"]["agent_recorded"] is False
    assert rows["old-plain"]["agent_recorded"] is None
    assert rows["old-empty"]["agent_recorded"] is None
    assert {row["agent_run_id"] for row in rows.values()} == {None}
    detail = _get(auth_client, f"{LOGS}{rows['old-agent']['id']}/")["result"]
    assert (detail["agent"], detail["routing"]) == (None, None)

    runs = _get(auth_client, RUNS)
    assert (runs["count"], runs["unrecorded_request_count"]) == (0, 1)


def test_errors_group_by_category_and_open_in_logs(auth_client, mixed, now):
    window = {
        "start": (now - timedelta(hours=1)).isoformat(),
        "end": (now + timedelta(hours=1)).isoformat(),
    }
    response = auth_client.get(
        "/agentcc/analytics/error-breakdown/",
        {**window, "group_by": "error_category"},
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["group_by"] == "error_category"
    groups = {row["name"]: row for row in result["breakdown"]}
    assert {name: row["error_count"] for name, row in groups.items()} == {
        "provider": 1,
        "budget": 1,
        "rate_limit": 1,
        "denied": 1,
        "unknown": 1,
    }
    assert groups["provider"]["sample_error_message"] == "upstream failed"
    for name in ("provider", "budget", "rate_limit", "denied"):
        listed = _listed(
            auth_client,
            error_category=name,
            is_error="true",
            started_after=window["start"],
            started_before=window["end"],
        )
        assert len(listed) == groups[name]["error_count"], name

    # Only errors have a category: usage and cost never answer it as a group.
    usage = auth_client.get(
        "/agentcc/analytics/cost-breakdown/", {**window, "group_by": "error_category"}
    )
    assert usage.json()["result"]["group_by"] != "error_category"


def test_values_the_gateway_would_never_send_are_left_out():
    facts = entry_facts(
        {
            "agent": {
                "run_id": "r" * 300,
                "agent_id": "a\x00b",
                "step": 7,
                "turn": True,
            },
            "error_category": ["budget"],
            "attempts": [None, "x", {"error_class": None}],
            "routing": "stable",
        }
    )
    assert facts == {}
    assert entry_facts({"agent": None, "attempts": None, "routing": None}) == {}


def test_the_facts_never_raise_what_a_stored_log_costs(organization, now):
    """Stored log bytes are billed per GB on Cloud."""
    ingest_request_logs(
        [
            _entry(organization, "req-1", now, metadata={"team": "recall"}),
            _entry(
                organization,
                "req-2",
                now,
                metadata={"team": "recall"},
                agent=deepcopy(AGENT),
                attempts=[{"index": 1, "error_class": "timeout"}],
            ),
        ]
    )
    plain, with_agent = AgentccRequestLog.no_workspace_objects.filter(
        organization=organization
    ).order_by("request_id")
    assert with_agent.metadata[FACTS_KEY]["agent"]["run_id"] == "run_R2"
    assert _stored_payload_bytes(with_agent) == _stored_payload_bytes(plain) > 0


@pytest.fixture
def runs(organization, now):
    at = now - timedelta(minutes=30)

    def call(request_id, seconds, run_id, step, model="gpt-4o", **fields):
        agent = {"run_id": run_id, "step": step, **fields.pop("agent", {})}
        started = at + timedelta(seconds=seconds)
        return _entry(
            organization, request_id, started, model=model, agent=agent, **fields
        )

    ingest_request_logs(
        [
            # Sent out of order: the run reads in the order it ran.
            call("a-3", 20, "run-a", "act", "claude", agent={"agent_id": "writer"}),
            call("a-1", 0, "run-a", "plan", agent={"workflow": "report"}),
            call(
                "a-2",
                10,
                "run-a",
                "act",
                status_code=502,
                is_error=True,
                cost=0,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                metadata={"cost_source": "unpriced"},
            ),
            call("b-1", 60, "run-b", "final", agent={"agent_id": "closer"}),
            _denied_tool_call(
                organization, "evt-b", at + timedelta(seconds=61), "run-b"
            ),
            call("old", -3 * 24 * 3600, "run-old", "plan"),
            _entry(organization, "plain", at),
        ]
    )


def test_runs_are_grouped_on_the_server(auth_client, runs, now):
    page = _get(auth_client, RUNS)
    assert (page["count"], page["total_pages"], page["current_page"]) == (2, 1, 1)
    assert page["unrecorded_request_count"] == 0
    run_b, run_a = page["results"]
    assert run_a["run_id"] == "run-a"
    assert (run_a["agent_id"], run_a["workflow"]) == ("writer", None)
    assert run_a["steps"] == ["plan", "act"]
    assert run_a["models"] == ["gpt-4o", "claude"]
    assert (run_a["request_count"], run_a["error_count"]) == (3, 1)
    assert (run_a["total_cost"], run_a["unpriced_request_count"]) == ("0.020000", 1)
    assert run_a["total_tokens"] == 60
    # From the first start to the end of the last answer.
    assert run_a["duration_ms"] == 20_500
    # A denied tool call is one of the run's requests and an error; no model.
    assert run_b["run_id"] == "run-b"
    assert (run_b["request_count"], run_b["error_count"]) == (2, 1)
    assert (run_b["steps"], run_b["models"]) == (["final", "tool"], ["gpt-4o"])


def test_the_runs_window_and_pages(auth_client, runs, now):
    week = {"start": (now - timedelta(days=7)).isoformat(), "end": now.isoformat()}
    ids = [run["run_id"] for run in _get(auth_client, RUNS, **week)["results"]]
    assert ids == ["run-b", "run-a", "run-old"]

    pages = [_get(auth_client, RUNS, **week, limit=2, page=n) for n in (1, 2)]
    assert [page["count"] for page in pages] == [3, 3]
    assert [run["run_id"] for page in pages for run in page["results"]] == ids
    assert auth_client.get(RUNS, {**week, "page": 9}).status_code == 404

    too_long = {**week, "start": (now - timedelta(days=60)).isoformat()}
    assert auth_client.get(RUNS, too_long).status_code == 400
    reversed_window = {"start": week["end"], "end": week["start"]}
    assert auth_client.get(RUNS, reversed_window).status_code == 400


@pytest.mark.parametrize(
    ("q", "expected"),
    [
        ("run-a", ["run-a"]),
        ("CLOSER", ["run-b"]),
        ("claude", ["run-a"]),
        ("report", ["run-a"]),
        ("tool", ["run-b"]),
        ("nothing", []),
    ],
)
def test_a_search_finds_runs_and_keeps_their_totals(auth_client, runs, q, expected):
    results = _get(auth_client, RUNS, q=q)["results"]
    assert [run["run_id"] for run in results] == expected
    # The run is counted whole, not only the request that matched.
    if expected == ["run-a"]:
        assert results[0]["request_count"] == 3


def test_the_api_description_names_the_new_route_and_fields():
    """The web client's generated contract is built from it."""
    router = DefaultRouter()
    router.register(
        "agentcc/request-logs", AgentccRequestLogViewSet, basename="request-log"
    )
    schema = OpenAPISchemaGenerator(
        info=openapi.Info(title="Request logs", default_version="v1"),
        patterns=router.urls,
    ).get_schema(public=True)

    def operation(suffix):
        [found] = [
            item["get"] for key, item in schema["paths"].items() if key.endswith(suffix)
        ]
        return found

    runs = operation("request-logs/runs/")
    assert {parameter["name"] for parameter in runs["parameters"]} == {
        "start",
        "end",
        "q",
        "page",
        "limit",
    }
    assert runs["responses"]["200"]["schema"]["$ref"].endswith(
        "/AgentccRunListResponse"
    )
    listed = {parameter["name"] for parameter in operation("logs/")["parameters"]}
    assert {
        "run_id",
        "agent_id",
        "step",
        "policy_variant",
        "error_class",
        "error_category",
    } <= listed

    row = schema["definitions"]["AgentccRequestLog"]["properties"]
    assert row["agent_run_id"]["type"] == "string"
    assert row["agent_recorded"]["type"] == "boolean"
    assert row["error_classes"]["type"] == "array"
    detail = schema["definitions"]["AgentccRequestLogDetail"]["properties"]
    assert "agent_run_id" in detail and "policy_variant" in detail
    for name in ("agent", "routing"):
        assert "$ref" in detail[name] or detail[name]["type"] == "object", name


def test_a_resent_batch_does_not_count_a_run_twice(auth_client, organization, now):
    entry = _entry(organization, "once", now, agent={"run_id": "R1"})
    ingest_request_logs([entry])
    ingest_request_logs([deepcopy(entry)])
    [run] = _get(auth_client, RUNS)["results"]
    assert run["request_count"] == 1


def test_another_organizations_runs_are_never_listed(auth_client, runs, now):
    """Also when it used the same run id, or its rows match the search."""
    other = Organization.objects.create(name="Another organization")
    agent = {"agent_id": "writer", "step": "verify"}
    ingest_request_logs(
        [
            _entry(other, "theirs", now, agent={**agent, "run_id": "run-a"}),
            _entry(other, "theirs-2", now, agent={**agent, "run_id": "run-theirs"}),
        ]
    )
    page = _get(auth_client, RUNS)
    assert [run["run_id"] for run in page["results"]] == ["run-b", "run-a"]
    assert page["results"][1]["steps"] == ["plan", "act"]
    assert page["results"][1]["request_count"] == 3
    assert _get(auth_client, RUNS, q="verify")["count"] == 0
