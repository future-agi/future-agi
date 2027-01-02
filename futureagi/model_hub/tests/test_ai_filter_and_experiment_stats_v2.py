"""Unit tests for smart AI filter tool recovery and v2 experiment stats fallback."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.views.ai_filter import _run_smart_agent, _validate_smart_filters
from model_hub.views.experiments import ExperimentStatsV2View

pytestmark = pytest.mark.unit

MODEL_PROP = "system_attribute:traces:model_name"


def _tool_call(call_id: str, name: str, payload: dict):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(payload)),
    )


def _turn(*tool_calls):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="", tool_calls=list(tool_calls))
            )
        ]
    )


def _llm_turns(turns):
    turn_iter = iter(turns)

    class _FakeLLM:
        def __init__(self, **kwargs):
            pass

        def _get_completion_with_tools(self, messages, tools, **kwargs):
            return next(turn_iter)

    return _FakeLLM


def test_smart_agent_merges_grounded_values_across_multiple_searches(monkeypatch):
    schema = [
        {
            "field": "model_name",
            "property_id": MODEL_PROP,
            "label": "Model",
            "category": "system",
            "type": "string",
        }
    ]
    turns = [
        _turn(
            _tool_call(
                "t1",
                "get_field_values",
                {"field_id": MODEL_PROP, "search_query": "gpt"},
            ),
            _tool_call(
                "t2",
                "get_field_values",
                {"field_id": MODEL_PROP, "search_query": "claude"},
            ),
        ),
        _turn(
            _tool_call(
                "t3",
                "submit_filter",
                {
                    "filters": [
                        {"field": MODEL_PROP, "operator": "is", "value": "gpt-4o"},
                        {
                            "field": MODEL_PROP,
                            "operator": "is",
                            "value": "claude-sonnet-4",
                        },
                    ]
                },
            )
        ),
    ]
    monkeypatch.setattr("agentic_eval.core.llm.llm.LLM", _llm_turns(turns))

    def fake_fetch(_fid, *, search_query):
        return ["gpt-4o"] if search_query == "gpt" else ["claude-sonnet-4"]

    filters = _run_smart_agent("gpt or claude", schema, fake_fetch)
    assert [f["value"] for f in filters] == [["gpt-4o", "claude-sonnet-4"]]


_MODEL_SCHEMA = [
    {
        "field": "model_name",
        "property_id": MODEL_PROP,
        "label": "Model",
        "category": "system",
        "type": "string",
    }
]
STATUS_PROP = "system_attribute:traces:status"
_MODEL_AND_STATUS_SCHEMA = [
    *_MODEL_SCHEMA,
    {
        "field": "status",
        "property_id": STATUS_PROP,
        "label": "Status",
        "category": "system",
        "type": "string",
    },
]
_GROUNDED = {
    MODEL_PROP: ("gpt-4o", "claude-sonnet-4", "gemini"),
    STATUS_PROP: ("OK", "ERROR"),
}


def _row(prop, operator, value):
    return {"field": prop, "operator": operator, "value": value}


def test_smart_filters_merge_same_field_is_rows_into_any_of():
    filters = _validate_smart_filters(
        [
            _row(MODEL_PROP, "is", "gpt-4o"),
            _row(MODEL_PROP, "is", "claude-sonnet-4"),
        ],
        _MODEL_SCHEMA,
        _GROUNDED,
    )
    assert filters == [
        {
            "field": "model_name",
            "property_id": MODEL_PROP,
            "operator": "is",
            "value": ["gpt-4o", "claude-sonnet-4"],
        }
    ]


def test_smart_filters_keep_is_not_rows_separate():
    filters = _validate_smart_filters(
        [
            _row(MODEL_PROP, "is_not", "gpt-4o"),
            _row(MODEL_PROP, "is_not", "claude-sonnet-4"),
        ],
        _MODEL_SCHEMA,
        _GROUNDED,
    )
    assert [(f["operator"], f["value"]) for f in filters] == [
        ("is_not", "gpt-4o"),
        ("is_not", "claude-sonnet-4"),
    ]


def test_smart_filters_keep_is_rows_on_different_fields_separate():
    filters = _validate_smart_filters(
        [_row(MODEL_PROP, "is", "gpt-4o"), _row(STATUS_PROP, "is", "OK")],
        _MODEL_AND_STATUS_SCHEMA,
        _GROUNDED,
    )
    assert [(f["property_id"], f["value"]) for f in filters] == [
        (MODEL_PROP, "gpt-4o"),
        (STATUS_PROP, "OK"),
    ]


def test_smart_filters_merge_drops_duplicate_values_and_keeps_order():
    filters = _validate_smart_filters(
        [
            _row(MODEL_PROP, "is", "gpt-4o"),
            _row(STATUS_PROP, "is", "OK"),
            _row(MODEL_PROP, "is", "GPT-4O"),
            _row(MODEL_PROP, "is", "gemini"),
        ],
        _MODEL_AND_STATUS_SCHEMA,
        _GROUNDED,
    )
    assert [(f["property_id"], f["value"]) for f in filters] == [
        (MODEL_PROP, ["gpt-4o", "gemini"]),
        (STATUS_PROP, "OK"),
    ]


def test_smart_filters_single_is_row_keeps_scalar_value():
    filters = _validate_smart_filters(
        [_row(MODEL_PROP, "is", "gpt-4o")], _MODEL_SCHEMA, _GROUNDED
    )
    assert filters[0]["value"] == "gpt-4o"


# TraceFilterPanel's aiFilterSchema sends these panel types as they are.
@pytest.mark.parametrize(
    ("ftype", "values"),
    [
        ("array", ("prod", "beta")),
        ("map", ("prod", "beta")),
        ("boolean", ("true", "false")),
    ],
)
def test_smart_agent_keeps_is_rows_on_no_any_of_field_separate(
    monkeypatch, ftype, values
):
    col_prop = "dataset_column:tags_col"
    schema = [
        {
            "field": "tags_col",
            "property_id": col_prop,
            "label": "Tags",
            "category": "dataset_column",
            "type": ftype,
        }
    ]
    seen_messages = []
    turns = iter(
        [
            _turn(
                _tool_call(
                    "t1",
                    "get_field_values",
                    {"field_id": col_prop, "search_query": values[0]},
                ),
                _tool_call(
                    "t2",
                    "get_field_values",
                    {"field_id": col_prop, "search_query": values[1]},
                ),
            ),
            _turn(
                _tool_call(
                    "t3",
                    "submit_filter",
                    {
                        "filters": [
                            _row(col_prop, "is", values[0]),
                            _row(col_prop, "is", values[1]),
                        ]
                    },
                )
            ),
        ]
    )

    class _RecordingLLM:
        def __init__(self, **kwargs):
            pass

        def _get_completion_with_tools(self, messages, tools, **kwargs):
            seen_messages.append(messages[1]["content"])
            return next(turns)

    monkeypatch.setattr("agentic_eval.core.llm.llm.LLM", _RecordingLLM)

    filters = _run_smart_agent(
        "prod or beta",
        schema,
        lambda _fid, *, search_query: [search_query],
    )
    assert [(f["operator"], f["value"]) for f in filters] == [
        ("is", values[0]),
        ("is", values[1]),
    ]
    # The operator legend has no entry for these types: the model sees string.
    assert '"t": "string"' in seen_messages[0]
    assert f'"t": "{ftype}"' not in seen_messages[0]


def test_smart_agent_recovers_from_unknown_field_and_blank_search(monkeypatch):
    schema = [
        {
            "field": "model_name",
            "property_id": MODEL_PROP,
            "label": "Model",
            "category": "system",
            "type": "string",
        }
    ]
    turns = [
        _turn(
            _tool_call(
                "t1",
                "get_field_values",
                {"field_id": "nonexistent", "search_query": "x"},
            ),
            _tool_call(
                "t2",
                "get_field_values",
                {"field_id": MODEL_PROP, "search_query": ""},
            ),
        ),
        _turn(
            _tool_call(
                "t3",
                "get_field_values",
                {"field_id": "model_name", "search_query": "gpt"},
            )
        ),
        _turn(
            _tool_call(
                "t4",
                "submit_filter",
                {
                    "filters": [
                        {"field": MODEL_PROP, "operator": "is", "value": "gpt-4o"}
                    ]
                },
            )
        ),
    ]
    monkeypatch.setattr("agentic_eval.core.llm.llm.LLM", _llm_turns(turns))

    filters = _run_smart_agent(
        "gpt models", schema, lambda _fid, *, search_query: ["gpt-4o"]
    )
    assert filters == [
        {
            "field": "model_name",
            "property_id": MODEL_PROP,
            "operator": "is",
            "value": "gpt-4o",
        }
    ]


def test_experiment_stats_v2_delegates_to_v1_when_snapshot_missing():
    exp_id = uuid.uuid4()
    org = SimpleNamespace(id=uuid.uuid4())
    experiment = SimpleNamespace(
        id=exp_id,
        snapshot_dataset_id=None,
        snapshot_dataset=None,
        dataset_id=uuid.uuid4(),
    )
    qs = MagicMock()
    qs.select_related.return_value.prefetch_related.return_value.get.return_value = (
        experiment
    )
    v1_response = SimpleNamespace(status_code=200, data={"result": {"table_data": []}})
    request = SimpleNamespace(organization=org)

    with (
        patch("model_hub.utils.workspace_scope.request_organization", return_value=org),
        patch(
            "model_hub.views.experiments._scoped_experiment_queryset", return_value=qs
        ),
        patch(
            "model_hub.views.experiments.ExperimentStatsView.get",
            return_value=v1_response,
        ) as mock_v1_get,
    ):
        resp = ExperimentStatsV2View().get(request, exp_id)

    assert resp is v1_response
    mock_v1_get.assert_called_once_with(request, exp_id)


def test_experiment_stats_v2_returns_empty_200_when_no_snapshot_or_dataset():
    exp_id = uuid.uuid4()
    org = SimpleNamespace(id=uuid.uuid4())
    experiment = SimpleNamespace(
        id=exp_id,
        snapshot_dataset_id=None,
        snapshot_dataset=None,
        dataset_id=None,
    )
    qs = MagicMock()
    qs.select_related.return_value.prefetch_related.return_value.get.return_value = (
        experiment
    )
    request = SimpleNamespace(organization=org)

    with (
        patch("model_hub.utils.workspace_scope.request_organization", return_value=org),
        patch(
            "model_hub.views.experiments._scoped_experiment_queryset", return_value=qs
        ),
    ):
        resp = ExperimentStatsV2View().get(request, exp_id)

    assert resp.status_code == 200
    assert resp.data["result"] == {
        "column_config": [],
        "table_data": [],
        "metadata": {"is_winner_chosen": False},
    }


def test_experiment_stats_v2_returns_500_on_unexpected_exception():
    exp_id = uuid.uuid4()
    org = SimpleNamespace(id=uuid.uuid4())
    qs = MagicMock()
    qs.select_related.return_value.prefetch_related.return_value.get.side_effect = (
        RuntimeError("boom")
    )
    request = SimpleNamespace(organization=org)

    with (
        patch("model_hub.utils.workspace_scope.request_organization", return_value=org),
        patch(
            "model_hub.views.experiments._scoped_experiment_queryset", return_value=qs
        ),
    ):
        resp = ExperimentStatsV2View().get(request, exp_id)

    assert resp.status_code == 500
