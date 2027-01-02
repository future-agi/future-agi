"""Contract coverage for the error feed MCP tools.

The feed is read-only over MCP: list the issues, then pull the pattern
summary and traces behind one. These tests pin the operations those steps
map onto, the read-only hints a client shows before calling them, and the
page-size ceilings that keep a cluster's evidence inside the MCP response
limit.
"""

from typing import Any
from uuid import uuid4

import pytest
from django.urls import resolve
from jsonschema import Draft7Validator
from rest_framework.response import Response

from mcp_server.api_executor import DjangoAPIExecutor
from mcp_server.generated_registry import GeneratedToolRegistry
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.response_limits import MAX_RESPONSE_BYTES, bounded_response
from mcp_server.surface import Surface, listed_tools, run_search
from mcp_server.tests.test_tool_generation import CATALOG_PATH, CONTRACT_PATH
from mcp_server.tool_generation import generate_tool_manifest
from mcp_server.usage_helpers import get_enabled_tools
from model_hub.views.dataset_optimization import DatasetOptimizationViewSet
from tfc import ee_gating
from tfc.ee_gating import EEFeature, FeatureUnavailable
from tracer.views.feed._permissions import ErrorFeedLicenseRequired

OPERATIONS = [
    ("list_error_clusters", "GET", "/tracer/feed/issues/"),
    ("get_error_cluster", "GET", "/tracer/feed/issues/{cluster_id}/"),
    (
        "get_error_cluster_overview",
        "GET",
        "/tracer/feed/issues/{cluster_id}/overview/",
    ),
    ("list_error_cluster_traces", "GET", "/tracer/feed/issues/{cluster_id}/traces/"),
]
ERROR_FEED_NAMES = {name for name, _, _ in OPERATIONS}
# Triage writes, in the group a person consents to for writing.
ERROR_TRIAGE_NAMES = {"update_error_cluster", "start_error_cluster_analysis"}
OPTIMIZATION_NAMES = {
    "stop_optimization_run",
    "list_optimization_runs",
    "get_optimization_run",
    "create_optimization_run",
}


@pytest.fixture(scope="module")
def registry():
    return GeneratedToolRegistry.from_manifest()


@pytest.fixture(scope="module")
def generated():
    return {
        tool["name"]: tool
        for tool in generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)["tools"]
    }


def test_error_feed_group_is_exactly_the_read_surface(registry):
    """Triage writes stay out: the group only reads the feed.

    ``error_feed`` is consented to as read-only. Changing an issue's status,
    severity or assignee needs ``observability_eval_writes``, whose consent text
    names it. Filing an issue to Linear is not exposed.
    """
    assert {tool.name for tool in registry.list_by_groups(["error_feed"])} == {
        name for name, _, _ in OPERATIONS
    }


@pytest.mark.parametrize("name,method,path", OPERATIONS)
def test_tools_reuse_mounted_feed_operations(registry, name, method, path):
    tool = registry.get(name)

    assert tool.request["method"] == method
    assert tool.request["path"] == path
    assert tool.is_available()

    concrete = path
    for field in tool.request["parameters"]["path"]:
        concrete = concrete.replace("{" + field + "}", str(uuid4()))
    view = resolve(concrete).func
    cls = getattr(view, "cls", None) or getattr(view, "view_class", None)
    assert hasattr(cls, method.lower())


@pytest.mark.parametrize("name,_method,_path", OPERATIONS)
def test_reading_the_feed_is_annotated_read_only(registry, name, _method, _path):
    annotations = registry.get(name).annotations
    assert annotations["readOnlyHint"] is True
    assert annotations["destructiveHint"] is False
    assert annotations["openWorldHint"] is False


def test_cluster_detail_drops_the_rca_trail_but_keeps_the_analysis(registry):
    """The stored investigation trail alone runs past the 64KB MCP limit on deep
    analyses, so the tool returns the conclusion and its evidence ids only.
    """
    rca = {
        "synthesis": "Tool calls time out under load",
        "fix": "Raise the tool timeout",
        "confidence": "H",
        "evidence_trace_ids": [str(uuid4())],
        "trace": [{"type": "reasoning", "text": "x" * MAX_RESPONSE_BYTES}],
    }
    tool = registry.get("get_error_cluster")

    result = DjangoAPIExecutor._normalize_response(
        tool, Response({"status": True, "result": {"row": {}, "rca": rca}})
    )

    assert "trace" not in result["rca"]
    assert result["rca"]["synthesis"] == "Tool calls time out under load"
    assert result["rca"]["evidence_trace_ids"] == rca["evidence_trace_ids"]
    bounded_response(result)
    # An issue nobody has analysed carries no rca block at all.
    assert DjangoAPIExecutor._normalize_response(
        tool, Response({"status": True, "result": {"row": {}, "rca": None}})
    ) == {"row": {}, "rca": None}


@pytest.mark.parametrize(
    "name,field,maximum,rest_maximum",
    [
        ("get_error_cluster_overview", "rep_limit", 20, 200),
        ("list_error_cluster_traces", "limit", 100, 500),
    ],
)
def test_cluster_evidence_pages_are_capped_below_the_rest_bound(
    generated, name, field, maximum, rest_maximum
):
    """Cluster evidence carries whole trace inputs and outputs.

    The REST bounds let a caller ask for a page far larger than the 64KB MCP
    response limit, which only surfaces as a size error after the query runs.
    """
    schema = generated[name]["inputSchema"]["properties"][field]
    validator = Draft7Validator(schema)

    assert maximum < rest_maximum
    assert schema["maximum"] == maximum
    assert validator.is_valid(maximum)
    assert not validator.is_valid(maximum + 1)
    # The ceiling must not reject the default the view applies on its own.
    assert validator.is_valid(schema["default"])


def test_entitled_views_declare_matching_catalog_entitlements(registry):
    """Error Feed and Optimization tools must carry the exact EE entitlement
    checked by their underlying REST viewsets."""
    checked_error_feed = set()
    checked_optimization = set()
    for tool in registry.list_all():
        concrete = tool.request["path"]
        for field in tool.request["parameters"].get("path", ()):
            concrete = concrete.replace("{" + field + "}", str(uuid4()))
        try:
            view = resolve(concrete).func
        except Exception:
            continue
        cls = getattr(view, "cls", None) or getattr(view, "view_class", None)
        if cls is None:
            continue
        if issubclass(cls, ErrorFeedLicenseRequired):
            assert tool.entitlement == EEFeature.ERROR_FEED.value
            checked_error_feed.add(tool.name)
        if issubclass(cls, DatasetOptimizationViewSet):
            assert tool.entitlement == EEFeature.OPTIMIZATION.value
            checked_optimization.add(tool.name)

    assert checked_error_feed == ERROR_FEED_NAMES | ERROR_TRIAGE_NAMES
    assert checked_optimization == OPTIMIZATION_NAMES


def _enable_groups(mcp_connection, *groups):
    cfg = MCPToolGroupConfig._base_manager.get(connection=mcp_connection)
    updated = list(dict.fromkeys([*cfg.enabled_groups, *groups]))
    MCPToolGroupConfig._base_manager.filter(pk=cfg.pk).update(enabled_groups=updated)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "denied_feature,hidden_names,visible_names",
    [
        (EEFeature.ERROR_FEED.value, ERROR_FEED_NAMES, OPTIMIZATION_NAMES),
        (EEFeature.OPTIMIZATION.value, OPTIMIZATION_NAMES, ERROR_FEED_NAMES),
        (None, set(), ERROR_FEED_NAMES | OPTIMIZATION_NAMES),
    ],
)
def test_feature_denial_hides_only_its_own_tools(
    mcp_connection, monkeypatch, denied_feature, hidden_names, visible_names
):
    _enable_groups(mcp_connection, "error_feed", "optimization")

    monkeypatch.setattr(
        "tfc.capabilities.optimization.uses_cloud_optimization_plan", lambda: True
    )

    def check(feature, **_):
        if denied_feature is not None and feature == denied_feature:
            raise FeatureUnavailable(feature)

    monkeypatch.setattr("mcp_server.usage_helpers.check_ee_feature", check)
    enabled = get_enabled_tools(mcp_connection)

    assert not (hidden_names & enabled)
    assert visible_names <= enabled


@pytest.mark.django_db
@pytest.mark.parametrize(
    "denied_feature,tool_name,params",
    [
        (EEFeature.ERROR_FEED.value, "list_error_clusters", {}),
        (EEFeature.OPTIMIZATION.value, "create_optimization_run", {}),
    ],
)
def test_unentitled_direct_tool_call_is_blocked_before_dispatch(
    mcp_connection, auth_client, monkeypatch, denied_feature, tool_name, params
):
    _enable_groups(mcp_connection, "error_feed", "optimization")

    def check(feature, **_):
        if feature == denied_feature:
            raise FeatureUnavailable(feature)

    def fail_dispatch(*_, **__):
        pytest.fail("REST dispatch should not run for an unentitled tool")

    monkeypatch.setattr("mcp_server.usage_helpers.check_ee_feature", check)
    monkeypatch.setattr(DjangoAPIExecutor, "execute", fail_dispatch)

    response = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": tool_name, "params": params},
        format="json",
    )

    assert response.status_code == 403


@pytest.mark.django_db
def test_unlicensed_self_hosted_can_inspect_and_stop_existing_runs(
    mcp_connection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_groups(mcp_connection, "error_feed", "optimization")
    monkeypatch.setattr(ee_gating, "_try_capability_service", lambda *_, **__: False)
    monkeypatch.setattr(ee_gating, "is_oss", lambda: True)
    monkeypatch.setattr(
        "tfc.capabilities.optimization.uses_cloud_optimization_plan", lambda: False
    )

    enabled = get_enabled_tools(mcp_connection)

    assert not (ERROR_FEED_NAMES & enabled)
    history = {"list_optimization_runs", "get_optimization_run"}
    assert OPTIMIZATION_NAMES & enabled == history | {"stop_optimization_run"}

    # History is discoverable through search without expanding the default list.
    assert not OPTIMIZATION_NAMES.intersection(
        tool.name for tool in listed_tools(Surface(), enabled)
    )
    found = run_search(Surface(read_only=True), enabled, {"group": "optimization"})
    assert {tool["name"] for tool in found["tools"]} == history
