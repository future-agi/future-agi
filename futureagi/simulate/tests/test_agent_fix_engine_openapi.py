"""OpenAPI contract tests for AgentFixEngineViewSet binary archive routes."""

from __future__ import annotations

import pytest
from drf_yasg import openapi

from simulate.views.agent_fix import AgentFixEngineViewSet
from tfc.utils.api_serializers import ApiErrorResponseSerializer

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("action_name", ["source", "submitted"])
def test_engine_archive_routes_declare_gzip_file_response(action_name: str) -> None:
    view_fn = getattr(AgentFixEngineViewSet, action_name)
    overrides = getattr(view_fn, "_swagger_auto_schema", {})
    get_override = overrides.get("get") or overrides.get(None) or {}

    assert get_override.get("produces") == ["application/gzip"]
    responses = get_override.get("responses") or {}
    ok = responses.get(200) or responses.get("200")
    assert isinstance(ok, openapi.Response)
    assert ok.schema is not None
    assert ok.schema.type == openapi.TYPE_FILE


def test_engine_submitted_route_declares_not_found_response() -> None:
    overrides = getattr(AgentFixEngineViewSet.submitted, "_swagger_auto_schema", {})
    get_override = overrides.get("get") or overrides.get(None) or {}
    responses = get_override.get("responses") or {}

    assert responses.get(404) is ApiErrorResponseSerializer
