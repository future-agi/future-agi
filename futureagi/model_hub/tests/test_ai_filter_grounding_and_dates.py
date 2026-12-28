"""Unit tests for smart Ask AI grounding eligibility and datetime filter handling."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest import mock

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.views import ai_filter
from model_hub.views.ai_filter import (
    SmartFilterGroundingError,
    _authorize_smart_property_schema,
    _run_smart_agent,
    _validate_smart_filters,
)

pytestmark = pytest.mark.unit


def _tool_call(call_id: str, name: str, arguments: dict):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


def _llm_response(*tool_calls):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=None, tool_calls=list(tool_calls))
            )
        ]
    )


def test_authorize_smart_schema_drops_ungroundable_trace_rows_and_keeps_dates():
    workspace = SimpleNamespace(organization=SimpleNamespace(id="org-1"))
    raw_schema = [
        {
            "field": "annotator",
            "property_id": "annotation:annotator",
            "label": "Annotator",
            "category": "annotation",
            "type": "string",
        },
        {
            "field": "start_time",
            "property_id": "system_attribute:traces:start_time",
            "label": "Timestamp",
            "category": "system",
            "type": "datetime",
        },
        {
            "field": "model",
            "property_id": "system_attribute:traces:model",
            "label": "Model",
            "category": "system",
            "type": "string",
        },
        {
            "field": "annotator",
            "property_id": "annotation:annotator",
            "label": "Relabelled Annotator",
            "category": "annotation",
            "type": "datetime",
        },
    ]

    normalized = _authorize_smart_property_schema(
        raw_schema,
        source="traces",
        workspace=workspace,
        project_ids=["00000000-0000-4000-8000-000000000001"],
    )

    assert [row["property_id"] for row in normalized] == [
        "system_attribute:traces:start_time",
        "system_attribute:traces:model",
    ]
    assert normalized[0]["type"] == "datetime"


def test_authorize_smart_schema_resets_date_type_for_dataset_and_simulation():
    workspace = SimpleNamespace(organization=SimpleNamespace(id="org-1"))

    dataset_rows = _authorize_smart_property_schema(
        [
            {
                "field": "created_col",
                "property_id": "dataset_column:created_col",
                "label": "Created",
                "category": "dataset_column",
                "type": "datetime",
            }
        ],
        source="dataset",
        workspace=workspace,
        dataset_id="00000000-0000-4000-8000-000000000002",
    )
    assert dataset_rows[0]["type"] == "string"

    sim_rows = _authorize_smart_property_schema(
        [
            {
                "field": "status",
                "property_id": "system_attribute:simulation:status",
                "label": "Status",
                "category": "system",
                "type": "datetime",
            }
        ],
        source="simulation",
        workspace=workspace,
        simulation_scope={"workspace_id": "ws-1"},
    )
    assert sim_rows[0]["type"] == "string"


def test_validate_smart_filters_accepts_valid_dates_and_drops_invalid_bounds():
    schema = [
        {
            "field": "start_time",
            "property_id": "system_attribute:traces:start_time",
            "label": "Timestamp",
            "category": "system",
            "type": "datetime",
        },
        {
            "field": "model",
            "property_id": "system_attribute:traces:model",
            "label": "Model",
            "category": "system",
            "type": "string",
        },
    ]

    accepted = _validate_smart_filters(
        [
            {
                "field": "system_attribute:traces:start_time",
                "operator": "greater_than",
                "value": "2026-12-01",
            },
            {
                "field": "system_attribute:traces:start_time",
                "operator": "between",
                "value": ["2026-12-01", "2026-12-10"],
            },
            {
                "field": "system_attribute:traces:start_time",
                "operator": "greater_than",
                "value": "2026-02-30",
            },
            {
                "field": "system_attribute:traces:start_time",
                "operator": "is",
                "value": "2026-12-01",
            },
        ],
        schema,
        {},
    )

    assert accepted == [
        {
            "field": "start_time",
            "property_id": "system_attribute:traces:start_time",
            "operator": "greater_than",
            "value": "2026-12-01",
        },
        {
            "field": "start_time",
            "property_id": "system_attribute:traces:start_time",
            "operator": "between",
            "value": ["2026-12-01", "2026-12-10"],
        },
    ]

    with pytest.raises(SmartFilterGroundingError):
        _validate_smart_filters(
            [
                {
                    "field": "system_attribute:traces:model",
                    "operator": "is",
                    "value": "gpt-4o",
                }
            ],
            schema,
            {},
        )


def test_run_smart_agent_refuses_get_field_values_for_datetime_and_accepts_range(
    monkeypatch,
):
    schema = [
        {
            "field": "start_time",
            "property_id": "system_attribute:traces:start_time",
            "label": "Timestamp",
            "category": "system",
            "type": "datetime",
        }
    ]
    fetch_mock = mock.MagicMock()
    turns = iter(
        [
            _llm_response(
                _tool_call(
                    "tc-1",
                    "get_field_values",
                    {
                        "field_id": "system_attribute:traces:start_time",
                        "search_query": "2026",
                    },
                )
            ),
            _llm_response(
                _tool_call(
                    "tc-2",
                    "submit_filter",
                    {
                        "filters": [
                            {
                                "field": "system_attribute:traces:start_time",
                                "operator": "greater_than",
                                "value": "2026-12-01",
                            }
                        ]
                    },
                )
            ),
        ]
    )
    seen_messages = []

    class _FakeLLM:
        def __init__(self, **kwargs):
            pass

        def _get_completion_with_tools(self, messages, tools, **kwargs):
            seen_messages.append(messages)
            return next(turns)

    monkeypatch.setattr("agentic_eval.core.llm.llm.LLM", _FakeLLM)

    result = _run_smart_agent(
        "traces after 2026-12-01",
        schema,
        fetch_mock,
    )

    fetch_mock.assert_not_called()
    assert result == [
        {
            "field": "start_time",
            "property_id": "system_attribute:traces:start_time",
            "operator": "greater_than",
            "value": "2026-12-01",
        }
    ]
    user_prompt = seen_messages[0][1]["content"]
    fields_line = user_prompt.split("Available fields (1):\n", 1)[1].split("\n", 1)[0]
    assert "v_searchable" not in fields_line


def test_ai_filter_view_returns_empty_filters_when_all_rows_ungroundable(monkeypatch):
    factory = APIRequestFactory()
    request = factory.post(
        "/model-hub/ai-filter/",
        {
            "mode": "smart",
            "source": "traces",
            "project_id": "00000000-0000-4000-8000-000000000001",
            "query": "traces annotated by bob",
            "schema": [
                {
                    "field": "annotator",
                    "property_id": "annotation:annotator",
                    "label": "Annotator",
                    "category": "annotation",
                    "type": "string",
                }
            ],
        },
        format="json",
    )
    user = SimpleNamespace(
        id="user-1",
        is_authenticated=True,
        organization=SimpleNamespace(id="org-1"),
    )
    force_authenticate(request, user=user)
    request.workspace = SimpleNamespace(
        id="ws-1", organization=SimpleNamespace(id="org-1")
    )

    run_smart_mock = mock.MagicMock()
    monkeypatch.setattr(ai_filter, "_run_smart_agent", run_smart_mock)
    monkeypatch.setattr(
        ai_filter,
        "_resolve_project_ids",
        lambda workspace, project_id=None: [str(project_id)],
    )
    monkeypatch.setattr(
        ai_filter,
        "_bounded_ai_filter_postgres",
        lambda deadline: mock.MagicMock(
            __enter__=lambda s: None, __exit__=lambda s, *a: False
        ),
    )

    response = ai_filter.AIFilterView.as_view()(request)
    assert response.status_code == 200
    assert response.data["result"] == {"filters": []}
    run_smart_mock.assert_not_called()
