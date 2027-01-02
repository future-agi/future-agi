"""Contract coverage for the scenario lifecycle and run readiness tools: the
scenario list with its lifecycle, validation, archive and restore, revisions,
versions and source changes, and the readiness of a version pairing. The tests
pin the operations each tool reuses and the spend each admits to.
"""

from uuid import uuid4

import pytest
from django.urls import resolve
from rest_framework.response import Response

from mcp_server.generated_registry import GeneratedToolRegistry
from simulate.services import harness_scenario_actions
from simulate.services.harness_versioning import read as version_reads
from simulate.views import harness_job
from simulate.views.harness_environment import HarnessEnvironmentViewSet

H = "/simulate/api/harness-environments/{id}/"

TOOLS = [
    ("list_harness_scenarios", "GET", "/simulate/api/harness-jobs/{id}/scenarios/"),
    ("list_environment_versions", "GET", H + "versions/"),
    (
        "get_environment_source_changes",
        "GET",
        H + "versions/environment/{version_id}/source-changes/",
    ),
    ("validate_environment_scenarios", "POST", H + "scenarios/validate/"),
    ("get_scenario_validation", "GET", H + "scenarios/validate/"),
    ("get_running_scenario_validation", "GET", H + "scenarios/validate/running/"),
    ("archive_environment_scenario", "POST", H + "scenarios/{key}/archive/"),
    ("restore_environment_scenario", "POST", H + "scenarios/{key}/restore/"),
    ("list_scenario_revisions", "GET", H + "scenarios/{key}/revisions/"),
    ("get_scenario_records", "GET", H + "scenarios/{key}/records/"),
    ("get_environment_readiness_for_scenarios", "POST", H + "capabilities/"),
    ("list_environment_readiness_cases", "GET", H + "capabilities/cases/"),
    ("get_environment_readiness", "GET", H + "capabilities/"),
    ("recheck_environment_readiness", "POST", H + "capabilities/recheck/"),
    ("list_certified_pairings", "GET", H + "capabilities/history/"),
]
NAMES = {name for name, _, _ in TOOLS}
# Both run a build sandbox.
SPENDING = {"validate_environment_scenarios", "recheck_environment_readiness"}
WRITES = SPENDING | {"archive_environment_scenario", "restore_environment_scenario"}


@pytest.fixture(autouse=True)
def versioning_on(settings):
    """The tools here are offered only while their setting is on."""
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture(scope="module")
def registry():
    return GeneratedToolRegistry.from_manifest()


def test_tools_are_in_the_simulation_group(registry):
    assert NAMES <= {tool.name for tool in registry.list_by_groups(["simulation"])}


@pytest.mark.parametrize("name,method,path", TOOLS)
def test_tools_reuse_mounted_operations(registry, name, method, path):
    tool = registry.get(name)

    assert tool.request["method"] == method
    assert tool.request["path"] == path
    assert tool.is_available()
    concrete = path
    for field in tool.request["parameters"]["path"]:
        concrete = concrete.replace("{" + field + "}", str(uuid4()))
    view = resolve(concrete).func
    assert (getattr(view, "cls", None) or getattr(view, "view_class", None)) is not None


@pytest.mark.parametrize("name", sorted(NAMES))
def test_access_and_spend(registry, name):
    tool = registry.get(name)

    assert tool.annotations["readOnlyHint"] is (name not in WRITES)
    # Archive keeps the scenario's identity, runs and evidence; restore undoes it.
    assert tool.annotations["destructiveHint"] is False
    assert tool.annotations["openWorldHint"] is (name in SPENDING)


def test_validation_status_needs_its_job(registry):
    tool = registry.get("get_scenario_validation")

    assert tool.request["parameters"]["query"] == ["job_id"]
    assert "job_id" in tool.input_schema["required"]


def test_readiness_takes_the_pairing_and_selection(registry):
    query = set(
        registry.get("get_environment_readiness").request["parameters"]["query"]
    )

    assert query == {
        "agent_version_id",
        "environment_version_id",
        "suite_version_id",
        "keys",
        "exclude_keys",
        "trials",
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tool_name,service",
    [
        ("archive_environment_scenario", "archive_scenario"),
        ("restore_environment_scenario", "restore_scenario"),
    ],
)
def test_archive_and_restore_reach_their_view_with_the_key(
    auth_client, monkeypatch, tool_name, service
):
    environment = object()
    calls = []
    monkeypatch.setattr(version_reads, "require_versioning", lambda: None)
    monkeypatch.setattr(
        HarnessEnvironmentViewSet, "_job", lambda self, request, pk: environment
    )

    def act(job, key, **kwargs):
        calls.append((job, key, kwargs.get("reason")))
        return {"scenario_key": key, "lifecycle": None, "live": True}

    monkeypatch.setattr(harness_scenario_actions, service, act)
    params = {"id": str(uuid4()), "key": "refund-flow"}
    if service == "archive_scenario":
        params["reason"] = "duplicate"

    response = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": tool_name, "params": params},
        format="json",
    )

    assert response.status_code == 200, response.content
    assert calls == [(environment, "refund-flow", params.get("reason"))]


def test_scenario_list_takes_its_page_and_filters(registry):
    tool = registry.get("list_harness_scenarios")
    query = set(tool.request["parameters"]["query"])

    assert {"page", "limit", "search", "ordering", "group_by", "lifecycle"} <= query
    assert {"agent_version_id", "environment_version_id", "suite_version_id"} <= query
    assert tool.input_schema["properties"]["limit"]["maximum"] == 100


def test_readiness_for_many_scenarios_and_its_cases(registry):
    selection = registry.get("get_environment_readiness_for_scenarios")
    cases = registry.get("list_environment_readiness_cases")
    records = registry.get("get_scenario_records")

    # Either list selects; with neither, the whole suite.
    assert {"scenario_ids", "exclude_scenario_ids"} <= set(
        selection.input_schema["properties"]
    )
    assert {"bucket", "row", "cursor", "keys"} <= set(
        cases.request["parameters"]["query"]
    )
    assert cases.input_schema["properties"]["bucket"]["enum"] == [
        "eligible",
        "blocked",
        "stale",
        "untested",
    ]
    assert set(records.input_schema["required"]) == {"id", "key", "table"}


@pytest.mark.django_db
def test_scenario_list_filters_reach_the_view(auth_client, monkeypatch):
    seen = []

    class Provider:
        def list_scenarios(self, request, pk):
            from rest_framework.response import Response

            seen.append((pk, dict(request.query_params.items())))
            return Response({"count": 0, "next": None, "previous": None, "results": []})

    monkeypatch.setattr(harness_job, "get_harness_provider", lambda: Provider())
    environment = str(uuid4())

    response = auth_client.post(
        "/mcp/internal/tool-call/",
        {
            "tool_name": "list_harness_scenarios",
            "params": {
                "id": environment,
                "lifecycle": "archived",
                "page": 2,
                "limit": 25,
                "group_by": "",
            },
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    assert seen == [
        (
            environment,
            {"lifecycle": "archived", "page": "2", "limit": "25", "group_by": ""},
        )
    ]


@pytest.mark.django_db
def test_the_scenario_list_still_takes_blank_filters(auth_client, monkeypatch):
    seen = []

    class Provider:
        def list_scenarios(self, request, pk):
            from rest_framework.response import Response

            seen.append(dict(request.query_params.items()))
            return Response({"count": 0, "next": None, "previous": None, "results": []})

    monkeypatch.setattr(harness_job, "get_harness_provider", lambda: Provider())
    query = {"page": "2", "lifecycle": "", "environment_version_id": ""}

    response = auth_client.get(
        f"/simulate/api/harness-jobs/{uuid4()}/scenarios/", query
    )

    assert response.status_code == 200, response.content
    assert seen == [query]


def _scenario_list_seen(monkeypatch):
    seen = []

    class Provider:
        def list_scenarios(self, request, pk):
            from rest_framework.response import Response

            seen.append(dict(request.query_params.items()))
            return Response({"count": 0, "next": None, "previous": None, "results": []})

    monkeypatch.setattr(harness_job, "get_harness_provider", lambda: Provider())
    return seen


@pytest.mark.django_db
def test_the_scenario_list_still_takes_the_last_page_and_any_page_size(
    auth_client, monkeypatch
):
    """The paginator reads page=last as the last page and a page size that is not a whole number from 1 as the
    default; the list's query serializer lets both through as before."""
    seen = _scenario_list_seen(monkeypatch)
    for query in ({"page": "last"}, {"page": "last", "limit": "0"}, {"limit": "all"}):
        response = auth_client.get(
            f"/simulate/api/harness-jobs/{uuid4()}/scenarios/", query
        )
        assert response.status_code == 200, response.content
    assert seen == [{"page": "last"}, {"page": "last", "limit": "0"}, {"limit": "all"}]


@pytest.mark.django_db
def test_the_scenario_list_still_refuses_a_page_that_is_no_page(
    auth_client, monkeypatch
):
    seen = _scenario_list_seen(monkeypatch)
    for page in ("0", "first"):
        response = auth_client.get(
            f"/simulate/api/harness-jobs/{uuid4()}/scenarios/", {"page": page}
        )
        assert response.status_code == 400, response.content
    assert seen == []


@pytest.mark.django_db
def test_the_mcp_scenario_list_can_ask_for_the_last_page(auth_client, monkeypatch):
    seen = _scenario_list_seen(monkeypatch)

    response = auth_client.post(
        "/mcp/internal/tool-call/",
        {
            "tool_name": "list_harness_scenarios",
            "params": {"id": str(uuid4()), "page": "last"},
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    assert seen == [{"page": "last"}]


def _scenario_list_lists_seen(monkeypatch):
    seen = []

    class Provider:
        def list_scenarios(self, request, pk):
            from rest_framework.response import Response

            seen.append(
                {key: request.query_params.getlist(key) for key in request.query_params}
            )
            return Response({"count": 0, "next": None, "previous": None, "results": []})

    monkeypatch.setattr(harness_job, "get_harness_provider", lambda: Provider())
    return seen


FIELD_FILTERS = {
    "coverage.task": ["cancel order"],
    "persona.accent_not": ["Scottish", "Welsh"],
}


@pytest.mark.django_db
def test_the_scenario_list_takes_field_and_field_not_filters(auth_client, monkeypatch):
    seen = _scenario_list_lists_seen(monkeypatch)

    response = auth_client.get(
        f"/simulate/api/harness-jobs/{uuid4()}/scenarios/",
        {"page": "1", **FIELD_FILTERS},
    )

    assert response.status_code == 200, response.content
    assert seen == [{"page": ["1"], **FIELD_FILTERS}]


@pytest.mark.django_db
def test_the_mcp_scenario_list_can_filter_by_field_and_still_by_field_not(
    auth_client, monkeypatch
):
    seen = _scenario_list_lists_seen(monkeypatch)

    def call(**filters):
        return auth_client.post(
            "/mcp/internal/tool-call/",
            {
                "tool_name": "list_harness_scenarios",
                "params": {"id": str(uuid4()), **filters},
            },
            format="json",
        )

    fields = {"coverage.task": ["cancel order"], "persona.accent": ["Scottish"]}
    response = call(**fields)
    assert response.status_code == 200, response.content
    assert seen == [fields]

    # The guide leaves the _not filters to the web app, but v1.68.3 offered them.
    earlier = call(**FIELD_FILTERS)
    assert earlier.status_code == 200, earlier.content
    assert "leave out persona.accent_not." in earlier.content.decode()
    assert seen == [fields, FIELD_FILTERS]


@pytest.mark.django_db
def test_an_empty_path_value_is_refused_before_any_route_is_resolved(auth_client):
    response = auth_client.post(
        "/mcp/internal/tool-call/",
        {
            "tool_name": "archive_environment_scenario",
            "params": {"id": str(uuid4()), "key": " "},
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "Missing required path parameter: key" in response.content.decode()


@pytest.mark.django_db
def test_an_id_that_is_not_a_uuid_is_a_missing_job_on_rest_and_through_mcp(auth_client):
    rest = auth_client.get("/simulate/api/harness-jobs/not-a-uuid/scenarios/")
    tool = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": "list_harness_scenarios", "params": {"id": "not-a-uuid"}},
        format="json",
    )

    assert rest.status_code == 404, rest.content
    assert tool.status_code == 404, tool.content


ENVIRONMENT_ID = str(uuid4())
VERSION_ID = str(uuid4())
PIECE_TOOLS = [
    (
        "set_environment_default_version",
        {"piece": "agent", "version_id": VERSION_ID, "expected_default_id": None},
        "move_default",
        {"piece": "agent", "version_id": VERSION_ID},
    ),
    (
        "get_environment_version_diff",
        {"piece": "environment", "version_id": VERSION_ID},
        "version_diff",
        {"piece": "environment", "version_id": VERSION_ID},
    ),
    (
        "discard_environment_draft",
        {"piece": "suite"},
        "discard_draft",
        {"piece": "suite"},
    ),
]


@pytest.mark.django_db
def test_tools_with_a_piece_in_their_route_are_listed(auth_client):
    response = auth_client.get("/mcp/internal/tools/")

    assert response.status_code == 200, response.content
    listed = {tool["name"] for tool in response.data["result"]["tools"]}
    assert {name for name, *_ in PIECE_TOOLS} <= listed


@pytest.mark.django_db
@pytest.mark.parametrize("tool_name,params,action,route_kwargs", PIECE_TOOLS)
def test_tools_with_a_piece_in_their_route_reach_their_view(
    auth_client, monkeypatch, tool_name, params, action, route_kwargs
):
    reached = []

    def handler(self, request, pk=None, **kwargs):
        reached.append({"pk": pk, **kwargs})
        return Response({"action": action})

    monkeypatch.setattr(HarnessEnvironmentViewSet, action, handler)

    response = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": tool_name, "params": {"id": ENVIRONMENT_ID, **params}},
        format="json",
    )

    assert response.status_code == 200, response.content
    assert response.data["result"]["data"] == {"action": action}
    assert reached == [{"pk": ENVIRONMENT_ID, **route_kwargs}]
