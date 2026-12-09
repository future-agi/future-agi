import json
from types import SimpleNamespace

import pytest

from model_hub.models.develop_dataset import Cell, Column, Dataset, Row


def test_shared_row_formatter_retains_persona_and_annotation_metadata():
    from model_hub.services.dataset_table_format import format_table_row

    column = SimpleNamespace(data_type="persona")
    cell = SimpleNamespace(
        id="cell",
        column_id="column",
        column=column,
        value="{'name': 'Ada'}",
        status="pass",
        feedback_info={"annotation": {"auto_annotate": True}},
        value_infos=json.dumps(
            {
                "metadata": json.dumps(
                    {
                        "response_time": 12,
                        "usage": {"total_tokens": 7},
                    }
                )
            }
        ),
    )
    result = format_table_row(
        SimpleNamespace(id="row", order=3),
        [cell],
        annotation_status=lambda feedback, value: "auto",
        search={"key": "Ada"},
        search_results={"cell": {"key_exists": True, "indices": [0]}},
    )
    assert result == {
        "row_id": "row",
        "order": 3,
        "column": {
            "cell_id": "cell",
            "cell_value": '{"name": "Ada"}',
            "metadata": {
                "response_time_ms": 12,
                "token_count": 7,
                "annotation": "auto",
            },
            "status": "pass",
            "value_infos": {
                "metadata": {
                    "response_time": 12,
                    "usage": {"total_tokens": 7},
                }
            },
            "feedback_info": {"annotation": {"auto_annotate": True}},
            "key_exists": True,
            "indices": [0],
        },
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
def test_live_table_projection_retains_exact_column_and_cell_shape(
    auth_client, organization, workspace
):
    dataset = Dataset.objects.create(
        name="Live projection", organization=organization, workspace=workspace
    )
    column = Column.objects.create(
        dataset=dataset, name="Question", data_type="text", source="OTHERS"
    )
    row = Row.objects.create(dataset=dataset, order=4)
    cell = Cell.objects.create(
        dataset=dataset, row=row, column=column, value="Unchanged"
    )
    response = auth_client.get(
        f"/model-hub/develops/{dataset.id}/get-dataset-table/",
        {"exact_snapshot": True, "page_size": 30},
    )
    assert response.status_code == 200, response.data
    result = response.json()["result"]
    assert result["column_config"] == [
        {
            "id": str(column.id),
            "name": "Question",
            "eval_tag": [],
            "is_frozen": None,
            "is_visible": True,
            "data_type": "text",
            "source_type": "text",
            "origin_type": "OTHERS",
            "source_id": None,
            "average_score": None,
            "order_index": 0,
            "status": column.status,
            "metadata": {"run_prompt": False, "run_prompt_id": []},
            "choices_map": {},
            "reason_column": False,
            "is_numeric_eval": False,
            "is_numeric_eval_percentage": False,
            "role": None,
        }
    ]
    assert result["table"][0]["row_id"] == str(row.id)
    assert result["table"][0]["order"] == 4
    assert result["table"][0][str(column.id)] == {
        "cell_id": str(cell.id),
        "cell_value": "Unchanged",
        "metadata": {
            "response_time_ms": None,
            "token_count": None,
            "annotation": None,
        },
        "status": "pass",
        "value_infos": [],
        "feedback_info": {},
    }
    assert result["metadata"]["total_rows"] == 1
    assert result["metadata"]["is_exact"] is True


@pytest.mark.parametrize(
    "value,kind,op,wanted,expected",
    [
        ("1.0", "number", "equals", 1, True),
        ("9", "number", "between", [2, 10], True),
        ("bad", "number", "greater_than", 1, False),
        ("true", "boolean", "equals", True, True),
        (None, "text", "is_null", None, True),
        ("Alpha", "text", "not_contains", "beta", True),
        ("Beta", "text", "in", ["alpha", "beta"], True),
        (["alpha"], "categorical", "in", ["alpha"], True),
        ([], "array", "is_null", None, True),
        (
            "2026-01-01T01:00:00+01:00",
            "datetime",
            "equals",
            "2026-01-01T00:00:00Z",
            True,
        ),
    ],
)
def test_snapshot_filter_values_use_canonical_types(value, kind, op, wanted, expected):
    from model_hub.services.dataset_version_table import _matches

    assert (
        _matches(
            value,
            {
                "filter_type": kind,
                "filter_op": op,
                "filter_value": wanted,
            },
        )
        is expected
    )
