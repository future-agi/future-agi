import json
from types import SimpleNamespace

import pytest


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
