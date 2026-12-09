"""Every generated OpenAPI operation has its own operationId.

Generated clients name one function per operationId. When two routes share an
id, the client generator keeps only one of them and the other route has no
generated method, so the ids must be unique in the emitted schema.
"""

import json
from collections import defaultdict
from pathlib import Path

import pytest
from drf_yasg import openapi
from drf_yasg.app_settings import swagger_settings

REPO_ROOT = Path(__file__).resolve().parents[3]
HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch"}

# Non-agentcc routes that share a view (or an id) with another route. The
# canonical route keeps drf-yasg's default id; the other route is named
# explicitly via ``swagger_route_operation_ids``.
EXPECTED_OPERATION_IDS = {
    ("post", "/accounts/appsmith/users/"): "accounts_appsmith_users_create",
    (
        "post",
        "/accounts/appsmith/users/{user_id}/",
    ): "accounts_appsmith_users_detail_create",
    (
        "patch",
        "/accounts/appsmith/users/",
    ): "accounts_appsmith_users_collection_partial_update",
    (
        "patch",
        "/accounts/appsmith/users/{user_id}/",
    ): "accounts_appsmith_users_partial_update",
    ("post", "/accounts/team/users/"): "accounts_team_users_create",
    ("post", "/accounts/team/users/{member_id}/"): "accounts_team_users_detail_create",
    ("delete", "/accounts/team/users/"): "accounts_team_users_collection_delete",
    ("delete", "/accounts/team/users/{member_id}/"): "accounts_team_users_delete",
    ("post", "/accounts/workspaces/"): "accounts_workspaces_create",
    (
        "post",
        "/accounts/workspaces/{workspace_id}/",
    ): "accounts_workspaces_detail_create",
    ("put", "/accounts/workspaces/"): "accounts_workspaces_collection_update",
    ("put", "/accounts/workspaces/{workspace_id}/"): "accounts_workspaces_update",
    ("delete", "/accounts/workspaces/"): "accounts_workspaces_collection_delete",
    ("delete", "/accounts/workspaces/{workspace_id}/"): "accounts_workspaces_delete",
    (
        "post",
        "/accounts/workspaces/{workspace_id}/members/",
    ): "accounts_workspaces_members_create",
    (
        "post",
        "/accounts/workspaces/{workspace_id}/members/{member_id}/",
    ): "accounts_workspaces_members_detail_create",
    (
        "delete",
        "/accounts/workspaces/{workspace_id}/members/",
    ): "accounts_workspaces_members_collection_delete",
    (
        "delete",
        "/accounts/workspaces/{workspace_id}/members/{member_id}/",
    ): "accounts_workspaces_members_delete",
    (
        "get",
        "/agent-playground/graphs/{id}/versions/",
    ): "agent-playground_graphs_versions_list",
    (
        "get",
        "/agent-playground/graphs/{id}/versions/{version_id}/",
    ): "agent-playground_graphs_versions_read",
    ("get", "/model-hub/experiments/{experiment_id}/"): "model-hub_experiments_read",
    (
        "get",
        "/model-hub/experiments/{experiment_id}/{row_id}/",
    ): "model-hub_experiments_row_read",
    (
        "get",
        "/model-hub/kb/supported-embedding-models",
    ): "model-hub_kb_supported-embedding-models_list",
    (
        "get",
        "/model-hub/kb/supported_embedding_models/",
    ): "model-hub_kb_supported_embedding_models",
    (
        "get",
        "/model-hub/optimize-dataset/{model_id}/",
    ): "model-hub_optimize-dataset_read",
    (
        "get",
        "/model-hub/optimize-dataset/{model_id}/{optimization_id}/",
    ): "model-hub_optimize-dataset_optimization_read",
    **{
        (method, "/simulate/api/harness/ingress/{token}/"): (
            f"simulate_api_harness_ingress_{action}"
        )
        for method, action in (
            ("get", "read"),
            ("post", "create"),
            ("put", "update"),
            ("patch", "partial_update"),
            ("delete", "delete"),
        )
    },
    **{
        (method, "/simulate/api/harness/ingress/{token}/{target_path}"): (
            f"simulate_api_harness_ingress_path_{action}"
        )
        for method, action in (
            ("get", "read"),
            ("post", "create"),
            ("put", "update"),
            ("patch", "partial_update"),
            ("delete", "delete"),
        )
    },
}


@pytest.fixture(scope="module")
def generated_schema():
    generator = swagger_settings.DEFAULT_GENERATOR_CLASS(
        info=openapi.Info(title="Future AGI API", default_version="v1"),
    )
    schema = generator.get_schema(request=None, public=True).as_odict()
    base = schema.get("basePath", "").rstrip("/")
    schema["paths"] = {base + key: value for key, value in schema["paths"].items()}
    return schema


def _operations(schema):
    for route, path_item in schema["paths"].items():
        for method, operation in path_item.items():
            if method in HTTP_METHODS:
                yield method, route, operation


def test_generated_non_ee_non_agentcc_operation_ids_are_unique(generated_schema):
    routes_by_id = defaultdict(list)
    for method, route, operation in _operations(generated_schema):
        if route.startswith("/usage/") or route.startswith("/agentcc/"):
            continue
        routes_by_id[operation["operationId"]].append(f"{method.upper()} {route}")

    duplicates = {
        operation_id: routes
        for operation_id, routes in sorted(routes_by_id.items())
        if len(routes) > 1
    }
    assert duplicates == {}


@pytest.mark.parametrize(
    ("method", "route"),
    sorted(EXPECTED_OPERATION_IDS),
    ids=[f"{m.upper()} {r}" for m, r in sorted(EXPECTED_OPERATION_IDS)],
)
def test_routes_sharing_an_id_get_their_own_operation_id(
    generated_schema, method, route
):
    operation = generated_schema["paths"][route][method]
    assert operation["operationId"] == EXPECTED_OPERATION_IDS[(method, route)]


def test_management_auto_schema_honours_swagger_route_operation_ids():
    from types import SimpleNamespace
    from unittest.mock import patch

    from tfc.utils.api_contracts import (
        ROUTE_OPERATION_IDS_ATTRIBUTE,
        ManagementAPIAutoSchema,
    )

    view = SimpleNamespace(
        **{
            ROUTE_OPERATION_IDS_ATTRIBUTE: {
                ("post", "/accounts/workspaces/{workspace_id}/"): (
                    "accounts_workspaces_detail_create"
                ),
            }
        }
    )
    inspector = ManagementAPIAutoSchema.__new__(ManagementAPIAutoSchema)
    inspector.view = view
    inspector.method = "POST"
    inspector.path = "/accounts/workspaces/{workspace_id}/"
    assert inspector.get_operation_id() == "accounts_workspaces_detail_create"

    inspector.path = "/accounts/workspaces/"
    with patch(
        "drf_yasg.inspectors.SwaggerAutoSchema.get_operation_id",
        return_value="accounts_workspaces_create",
    ):
        assert inspector.get_operation_id() == "accounts_workspaces_create"


def test_shared_non_agentcc_views_declare_expected_swagger_route_operation_ids():
    from accounts.views.appsmith import UserApiView
    from accounts.views.workspace import (
        WorkspaceManagementView,
        WorkspaceMembershipView,
    )
    from accounts.views.workspace_management import ManageTeamView
    from agent_playground.views.graph import GraphViewSet
    from model_hub.views.experiments import DatasetExperimentsView
    from model_hub.views.kb import KnowledgeBaseViewSet
    from model_hub.views.optimize_dataset import OptimizeDetailView
    from simulate.views.hosted_harness import HostedHarnessIngressProxyView

    views = [
        UserApiView,
        ManageTeamView,
        WorkspaceManagementView,
        WorkspaceMembershipView,
        GraphViewSet,
        DatasetExperimentsView,
        KnowledgeBaseViewSet,
        OptimizeDetailView,
        HostedHarnessIngressProxyView,
    ]
    declared = {}
    for cls in views:
        mapping = getattr(cls, "swagger_route_operation_ids", None)
        assert isinstance(mapping, dict) and mapping, f"{cls.__name__} missing mapping"
        for key, op_id in mapping.items():
            assert key not in declared, f"duplicate route key {key}"
            declared[key] = op_id

    assert len(declared) == 18
    assert len(set(declared.values())) == 18
    for key, op_id in declared.items():
        assert EXPECTED_OPERATION_IDS[key] == op_id


def test_usage_overview_contract_does_not_accept_workspace_id():
    # GET /usage/v2/usage-overview/ is organization-wide and answers 400 to a
    # workspace_id query parameter. The published REST contract and the MCP
    # tool generated from it must agree with that.
    swagger = json.loads(
        (REPO_ROOT / "api_contracts/openapi/swagger.json").read_text(encoding="utf-8")
    )
    operation = swagger["paths"]["/usage/v2/usage-overview/"]["get"]
    assert operation["operationId"] == "usage_v2_usage-overview_list"
    query = {p["name"] for p in operation.get("parameters", []) if p["in"] == "query"}
    assert query == {"period", "period_end"}

    manifest = json.loads(
        (REPO_ROOT / "futureagi/mcp_server/catalog/tools.generated.json").read_text(
            encoding="utf-8"
        )
    )
    (tool,) = [t for t in manifest["tools"] if t["name"] == "get_usage_overview"]
    assert tool["source"] == {"operationId": "usage_v2_usage-overview_list"}
    assert set(tool["inputSchema"].get("properties", {})) == {"period", "period_end"}
    assert "workspace_id" not in tool["inputSchema"].get("required", [])
