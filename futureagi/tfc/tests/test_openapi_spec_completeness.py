"""OpenAPI completeness, routed-views-vs-spec, and endpoint spot-check tests (OME-1667)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from django.urls import URLPattern, URLResolver, get_resolver

REPO_ROOT = Path(__file__).resolve().parents[3]
SWAGGER_PATH = REPO_ROOT / "api_contracts" / "openapi" / "swagger.json"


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


def _walk_url_patterns(patterns, prefix: str = "") -> set[str]:
    routes: set[str] = set()
    for pat in patterns:
        part = str(pat.pattern)
        if isinstance(pat, URLResolver):
            routes |= _walk_url_patterns(pat.url_patterns, prefix + part)
        elif isinstance(pat, URLPattern):
            routes.add(prefix + part)
    return routes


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

    # Spot-check routed Django views appear in the generated OpenAPI spec
    all_routes = _walk_url_patterns(get_resolver().url_patterns)
    assert any("annotation-queues" in r for r in all_routes)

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
    assert resp_200.get("schema", {}).get("$ref") == "#/definitions/QueueStatusResponse"
    param_names = {
        p.get("name")
        for p in (aq_path_item.get("parameters") or [])
        + (aq_delete.get("parameters") or [])
    }
    assert "id" in param_names

    # 2) OME-1517 AC3: Prompt stats avg_time field is explicitly nullable in OpenAPI
    definitions = spec.get("definitions") or {}
    prompt_stats_defs = [
        defn
        for name, defn in definitions.items()
        if "avg_time" in (defn.get("properties") or {})
    ]
    assert prompt_stats_defs, "Expected avg_time property in swagger.json definitions"
    assert any(
        defn["properties"]["avg_time"].get("x-nullable") is True
        for defn in prompt_stats_defs
    ), "Expected avg_time to be nullable (x-nullable: true) in swagger.json"

    # 3) Routed core API prefixes are represented in swagger.json
    for expected_prefix in ("/model-hub/", "/tracer/", "/accounts/"):
        assert any(p.startswith(expected_prefix) for p in paths), (
            f"No paths with prefix {expected_prefix!r} found in swagger.json"
        )
