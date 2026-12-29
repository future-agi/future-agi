"""OpenAPI completeness, routed-views-vs-spec parity, and endpoint spot-check tests (OME-1667)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from drf_yasg.generators import EndpointEnumerator

REPO_ROOT = Path(__file__).resolve().parents[3]
SWAGGER_PATH = REPO_ROOT / "api_contracts" / "openapi" / "swagger.json"

# Views explicitly omitted from drf-yasg output (e.g. swagger_schema = None).
_KNOWN_UNLISTED_ROUTED_PATHS = frozenset(
    {
        "/accounts/organization/audit-logs/",
        # Omega session exchange: an internal hand-off, auto_schema=None.
        "/accounts/omega/session-exchange/",
        # The /sos page's one-time code redeem; kept out of the public schema.
        "/accounts/sos/redeem/",
        # Frozen experiment results: swagger_schema = None until contracted.
        "/model-hub/experiments/v2/{}/frozen-results/",
        "/model-hub/experiments/v2/{}/frozen-results/{}/",
        "/tracer/charts/",
        "/tracer/charts/{}/",
        # Dataset public link reissue: hidden until the link shapes are contracted.
        "/tracer/shared-links/{}/reissue/",
        # Share link token rotation: hidden alongside reissue.
        "/tracer/shared-links/{}/rotate/",
        "/tracer/trace-annotation/",
        "/tracer/trace-annotation/{}/",
        "/usage/v2/retention/",
        "/usage/v2/retention/preview/",
        "/usage/v2/retention/update/",
        "/webhooks/ops/stats/",
    }
)

# Spec paths mounted only when the optional ee.cloud app is installed.
_EE_CLOUD_ONLY_PREFIXES = (
    "/usage/",
    "/telemetry/",
    "/licensing/",
    "/cloud/",
    "/v1/enterprise/",
    "/v1/internal/licenses",
    "/v1/self-hosted/",
)


def _normalize_path(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def _collect_refs(node, found: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/definitions/"):
            found.add(ref.removeprefix("#/definitions/"))
        for val in node.values():
            _collect_refs(val, found)
    elif isinstance(node, list):
        for item in node:
            _collect_refs(item, found)


def _all_param_names(path_item: dict, operation: dict) -> set[str]:
    return {
        p.get("name")
        for p in (path_item.get("parameters") or [])
        + (operation.get("parameters") or [])
        if isinstance(p, dict) and p.get("name")
    }


@pytest.mark.unit
def test_swagger_spec_has_zero_dangling_refs():
    spec = json.loads(SWAGGER_PATH.read_text(encoding="utf-8"))
    definitions = set((spec.get("definitions") or {}).keys())
    referenced: set[str] = set()
    _collect_refs(spec, referenced)
    dangling = sorted(referenced - definitions)
    assert dangling == [], f"Dangling $ref definitions in swagger.json: {dangling}"


@pytest.mark.unit
def test_routed_api_views_and_key_endpoints_spot_check():
    spec = json.loads(SWAGGER_PATH.read_text(encoding="utf-8"))
    paths = spec.get("paths") or {}
    assert len(paths) > 1000, f"Unexpectedly small OpenAPI path count: {len(paths)}"

    # Full bidirectional parity between routed Django DRF endpoints and swagger.json
    spec_norm = {_normalize_path(p): p for p in paths}
    routed_norm: set[str] = set()
    for path, _method, _callback in EndpointEnumerator().get_api_endpoints():
        routed_norm.add(_normalize_path(path))

    missing_in_spec = sorted(
        routed_norm - set(spec_norm) - _KNOWN_UNLISTED_ROUTED_PATHS
    )
    assert missing_in_spec == [], (
        f"Routed DRF endpoints missing from swagger.json ({len(missing_in_spec)}): "
        f"{missing_in_spec[:20]}"
    )

    orphan_spec_paths = sorted(
        spec_norm[p]
        for p in (set(spec_norm) - routed_norm)
        if not spec_norm[p].startswith(_EE_CLOUD_ONLY_PREFIXES)
    )
    assert orphan_spec_paths == [], (
        f"Non-EE-cloud swagger.json paths not routed in Django ({len(orphan_spec_paths)}): "
        f"{orphan_spec_paths[:20]}"
    )

    # 1) OME-1667 AC1: AnnotationQueueViewSet.destroy returns 200 with QueueStatusResponse
    aq_path_item = paths.get("/model-hub/annotation-queues/{id}/", {})
    aq_delete = aq_path_item.get("delete")
    assert aq_delete is not None, (
        "DELETE /model-hub/annotation-queues/{id}/ missing from swagger.json"
    )
    resp_200 = aq_delete.get("responses", {}).get("200")
    assert resp_200 is not None, (
        "200 response missing on DELETE /model-hub/annotation-queues/{id}/"
    )
    assert (
        resp_200.get("schema", {}).get("$ref") == "#/definitions/QueueArchiveResponse"
    )
    assert "id" in _all_param_names(aq_path_item, aq_delete)

    # 2) OME-1517 AC3: Prompt stats avg_time field is explicitly nullable in OpenAPI
    definitions = spec.get("definitions") or {}
    prompt_stats_defs = [
        defn
        for _name, defn in definitions.items()
        if "avg_time" in (defn.get("properties") or {})
    ]
    assert prompt_stats_defs, "Expected avg_time property in swagger.json definitions"
    assert any(
        defn["properties"]["avg_time"].get("x-nullable") is True
        for defn in prompt_stats_defs
    ), "Expected avg_time to be nullable (x-nullable: true) in swagger.json"

    # 3) Wave-9 OME-1667 5 required endpoint spot-checks:
    # 3a) POST /tracer/custom-eval-config/check_exists/
    check_exists_item = paths.get("/tracer/custom-eval-config/check_exists/", {})
    assert "post" in check_exists_item, (
        "POST /tracer/custom-eval-config/check_exists/ missing from swagger.json"
    )

    # 3b) GET /tracer/custom-eval-config/list_custom_eval_configs/
    list_custom_item = paths.get(
        "/tracer/custom-eval-config/list_custom_eval_configs/", {}
    )
    assert "get" in list_custom_item, (
        "GET /tracer/custom-eval-config/list_custom_eval_configs/ missing from swagger.json"
    )
    assert {"project_id", "task_id", "fresh"}.issubset(
        _all_param_names(list_custom_item, list_custom_item["get"])
    )

    # 3c) DELETE /model-hub/develops/{dataset_id}/delete_user_eval/{eval_id}/
    del_eval_item = paths.get(
        "/model-hub/develops/{dataset_id}/delete_user_eval/{eval_id}/", {}
    )
    assert "delete" in del_eval_item, (
        "DELETE /model-hub/develops/{dataset_id}/delete_user_eval/{eval_id}/ missing from swagger.json"
    )
    assert {"dataset_id", "eval_id"}.issubset(
        _all_param_names(del_eval_item, del_eval_item["delete"])
    )

    # 3d) DELETE /model-hub/develops/{dataset_id}/delete_column/{column_id}/
    del_col_item = paths.get(
        "/model-hub/develops/{dataset_id}/delete_column/{column_id}/", {}
    )
    assert "delete" in del_col_item, (
        "DELETE /model-hub/develops/{dataset_id}/delete_column/{column_id}/ missing from swagger.json"
    )
    assert {"dataset_id", "column_id"}.issubset(
        _all_param_names(del_col_item, del_col_item["delete"])
    )

    # 3e) GET /model-hub/scores/ with page and limit query params
    scores_item = paths.get("/model-hub/scores/", {})
    assert "get" in scores_item, "GET /model-hub/scores/ missing from swagger.json"
    scores_get_params = {
        p.get("name"): p.get("in")
        for p in (scores_item.get("parameters") or [])
        + (scores_item["get"].get("parameters") or [])
        if isinstance(p, dict)
    }
    assert scores_get_params.get("page") == "query"
    assert scores_get_params.get("limit") == "query"
