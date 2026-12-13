"""OpenAPI contract completeness, bidirectional route parity, and shape regression tests."""

import json
import re
from pathlib import Path

from django.apps import apps
from django.test import override_settings
from drf_yasg.generators import EndpointEnumerator
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from model_hub.views.scores import ScoreViewSet
from tfc.ee_loader import has_ee

SWAGGER_PATH = (
    Path(__file__).resolve().parents[3] / "api_contracts" / "openapi" / "swagger.json"
)
_PARAM_RE = re.compile(r"\{[^}]+\}")
_EE_CLOUD_PREFIXES = ("/usage/", "/telemetry/")
_EE_CONTROL_PLANE_PREFIXES = (
    "/v1/enterprise/",
    "/v1/internal/licenses",
    "/v1/self-hosted/activations",
)
_SPEC_ONLY_EXEMPT_PATHS = frozenset(
    {
        "/accounts/aws-marketplace/register/",
        "/accounts/aws-marketplace/resolve-customer/",
    }
)


def _load_swagger() -> dict:
    with SWAGGER_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _normalize_path(path: str) -> str:
    return _PARAM_RE.sub("{}", path)


def _is_hidden_operation(callback, method: str) -> bool:
    view_cls = getattr(callback, "cls", None)
    if view_cls is None:
        return False
    actions = getattr(callback, "actions", None) or {}
    handler_name = actions.get(method.lower()) or method.lower()
    handler = getattr(view_cls, handler_name, None)
    if handler is None:
        return False
    overrides = getattr(handler, "_swagger_auto_schema", None)
    if isinstance(overrides, dict):
        if "auto_schema" in overrides and overrides["auto_schema"] is None:
            return True
        method_override = overrides.get(method.lower())
        if (
            isinstance(method_override, dict)
            and "auto_schema" in method_override
            and method_override["auto_schema"] is None
        ):
            return True
    return False


def _walk_refs(node, dangling: set[str], definitions: set[str]) -> None:
    if isinstance(node, list):
        for item in node:
            _walk_refs(item, dangling, definitions)
        return
    if not isinstance(node, dict):
        return
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/definitions/"):
        name = ref.removeprefix("#/definitions/")
        if name not in definitions:
            dangling.add(ref)
    for value in node.values():
        _walk_refs(value, dangling, definitions)


def test_openapi_spec_has_zero_dangling_refs():
    spec = _load_swagger()
    definitions = set((spec.get("definitions") or {}).keys())
    dangling: set[str] = set()
    _walk_refs(spec, dangling, definitions)
    assert dangling == set(), f"Dangling OpenAPI $refs found: {sorted(dangling)[:20]}"


@override_settings(ROOT_URLCONF="tfc.openapi_urls")
def test_openapi_spec_bidirectional_route_parity():
    spec = _load_swagger()
    spec_paths = {_normalize_path(p) for p in (spec.get("paths") or {}).keys()}

    enumerator = EndpointEnumerator()
    routed_paths: set[str] = set()
    for path, method, callback in enumerator.get_api_endpoints():
        if _is_hidden_operation(callback, method):
            continue
        if path.startswith(("/swagger", "/redoc")):
            continue
        routed_paths.add(_normalize_path(path))

    missing_from_spec = sorted(routed_paths - spec_paths)
    assert not missing_from_spec, (
        f"Routed DRF views missing from swagger.json ({len(missing_from_spec)}): "
        f"{missing_from_spec[:20]}"
    )

    ee_cloud_mounted = has_ee("ee.cloud")
    ee_control_plane_mounted = has_ee("ee.cloud.control_plane") and apps.is_installed(
        "ee.cloud.control_plane"
    )
    orphan_spec_paths = []
    for path in sorted(spec_paths - routed_paths):
        if path in _SPEC_ONLY_EXEMPT_PATHS:
            continue
        if not ee_cloud_mounted and path.startswith(_EE_CLOUD_PREFIXES):
            continue
        if not ee_control_plane_mounted and path.startswith(_EE_CONTROL_PLANE_PREFIXES):
            continue
        orphan_spec_paths.append(path)

    assert not orphan_spec_paths, (
        f"Unrouted paths present in swagger.json ({len(orphan_spec_paths)}): "
        f"{orphan_spec_paths[:20]}"
    )


def test_openapi_spec_matches_runtime_endpoint_shapes():
    spec = _load_swagger()
    paths = spec["paths"]
    definitions = spec["definitions"]

    # 1. POST /tracer/custom-eval-config/check_exists/: typed body + 200 response
    check_exists = paths["/tracer/custom-eval-config/check_exists/"]["post"]
    assert "200" in check_exists["responses"]
    assert "201" not in check_exists["responses"]
    body_param = next(p for p in check_exists["parameters"] if p["in"] == "body")
    req_ref = body_param["schema"]["$ref"].removeprefix("#/definitions/")
    req_props = set(definitions[req_ref]["properties"].keys())
    assert {"project_name", "project_type", "eval_tags"} <= req_props
    resp_ref = check_exists["responses"]["200"]["schema"]["$ref"].removeprefix(
        "#/definitions/"
    )
    result_ref = definitions[resp_ref]["properties"]["result"]["$ref"].removeprefix(
        "#/definitions/"
    )
    assert {"exists", "message"} <= set(definitions[result_ref]["properties"].keys())

    # 2. GET /tracer/custom-eval-config/list_custom_eval_configs/: canonical query params, unpaginated 200
    list_configs = paths["/tracer/custom-eval-config/list_custom_eval_configs/"]["get"]
    query_names = {
        p["name"] for p in list_configs.get("parameters", []) if p["in"] == "query"
    }
    assert query_names == {"project_id", "task_id", "fresh"}
    assert "page" not in query_names and "limit" not in query_names
    list_resp_ref = list_configs["responses"]["200"]["schema"]["$ref"].removeprefix(
        "#/definitions/"
    )
    assert definitions[list_resp_ref]["properties"]["result"]["type"] == "array"

    # 3. GET /model-hub/scores/: exposes page & limit and accepts them at runtime
    scores_list = paths["/model-hub/scores/"]["get"]
    score_query_names = {
        p["name"] for p in scores_list.get("parameters", []) if p["in"] == "query"
    }
    assert {"page", "limit"} <= score_query_names

    # 4. DELETE /model-hub/annotation-queues/{id}/: 200 QueueDeleteResponse ({deleted, archived, queue_id})
    queue_delete = paths["/model-hub/annotation-queues/{id}/"]["delete"]
    assert "200" in queue_delete["responses"]
    assert "204" not in queue_delete["responses"]
    q_resp_ref = queue_delete["responses"]["200"]["schema"]["$ref"].removeprefix(
        "#/definitions/"
    )
    q_result_ref = definitions[q_resp_ref]["properties"]["result"]["$ref"].removeprefix(
        "#/definitions/"
    )
    assert {"deleted", "archived", "queue_id"} <= set(
        definitions[q_result_ref]["properties"].keys()
    )

    # 5. DELETE delete_column and delete_user_eval: 200 response (not 204)
    for delete_path in (
        "/model-hub/develops/{dataset_id}/delete_column/{column_id}/",
        "/model-hub/develops/{dataset_id}/delete_user_eval/{eval_id}/",
    ):
        op = paths[delete_path]["delete"]
        assert "200" in op["responses"], f"Expected 200 on DELETE {delete_path}"
        assert "204" not in op["responses"], f"Unexpected 204 on DELETE {delete_path}"

    # 6. POST /accounts/token/refresh/: documents rotated refresh field
    refresh_resp_ref = paths["/accounts/token/refresh/"]["post"]["responses"]["200"][
        "schema"
    ]["$ref"].removeprefix("#/definitions/")
    assert {"access", "refresh"} <= set(
        definitions[refresh_resp_ref]["properties"].keys()
    )


def test_scores_list_query_validation_accepts_page_and_limit():
    """ScoreViewSet.list accepts framework pagination params alongside ScoreListQuerySerializer."""
    factory = APIRequestFactory()
    drf_request = Request(factory.get("/model-hub/scores/?page=1&limit=10"))

    class _StubScoreViewSet(ScoreViewSet):
        def get_queryset(self):
            return []

        def paginate_queryset(self, queryset):
            return None

    view = _StubScoreViewSet()
    view.request = drf_request
    view.format_kwarg = None
    response = view.list(drf_request)
    assert response.status_code == 200
