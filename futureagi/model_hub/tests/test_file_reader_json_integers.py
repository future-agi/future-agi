import io
import json
from typing import Any

import pandas as pd
import pytest

from model_hub.models.choices import DataTypeChoices, determine_data_type
from model_hub.utils.file_reader import FileProcessor
from model_hub.views.datasets.create.file_upload import normalize_cell_value


def _make_file(name: str, content: str) -> io.BytesIO:
    file_obj = io.BytesIO(content.encode("utf-8"))
    file_obj.name = name
    return file_obj


def _read_json(name: str, payload: Any) -> pd.DataFrame:
    content = json.dumps(payload)
    frame, error = FileProcessor.process_file(_make_file(name, content))
    assert error is None
    return frame


def _read_jsonl(records: list[dict[str, Any]]) -> pd.DataFrame:
    content = "\n".join(json.dumps(record) for record in records)
    frame, error = FileProcessor.process_file(_make_file("data.jsonl", content))
    assert error is None
    return frame


def _upload_worker_values(
    frame: pd.DataFrame, column: str
) -> tuple[list[str | None], str]:
    def process_value(value: Any) -> Any:
        if isinstance(value, str):
            return None if value.strip() == "" else value
        return value

    def strip_value(value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            return None if stripped == "" else stripped
        return value

    data = frame.map(process_value)
    stripped = data[column].map(strip_value)
    data_type = determine_data_type(stripped)
    values = [normalize_cell_value(value, data_type=data_type) for value in stripped]
    return values, data_type


@pytest.mark.unit
def test_sparse_json_array_keeps_integer_digits_through_upload_worker():
    frame = _read_json(
        "data.json",
        [
            {"order_id": 9007199254740993},
            {},
            {"order_id": 1234567890123456789},
            {"order_id": 5},
            {"order_id": 0},
        ],
    )

    assert frame["order_id"].dtype == object
    assert frame.loc[0, "order_id"] == "9007199254740993"
    assert pd.isna(frame.loc[1, "order_id"])
    assert frame.loc[2, "order_id"] == "1234567890123456789"
    assert frame.loc[3, "order_id"] == "5"
    assert frame.loc[4, "order_id"] == "0"

    values, data_type = _upload_worker_values(frame, "order_id")

    assert values == [
        "9007199254740993",
        None,
        "1234567890123456789",
        "5",
        "0",
    ]
    assert data_type == DataTypeChoices.FLOAT.value


@pytest.mark.unit
def test_jsonl_sparse_integer_column_keeps_digits_and_missing_values():
    frame = _read_jsonl(
        [
            {"order_id": 9007199254740993},
            {"order_id": None},
            {},
            {"order_id": 5},
        ]
    )

    values, data_type = _upload_worker_values(frame, "order_id")

    assert values == ["9007199254740993", None, None, "5"]
    assert data_type == DataTypeChoices.FLOAT.value


@pytest.mark.unit
def test_json_explicit_null_preserves_integer_column_as_textual_numbers():
    frame = _read_json(
        "data.json",
        [{"order_id": 9007199254740993}, {"order_id": None}, {"order_id": 5}],
    )

    assert frame.loc[0, "order_id"] == "9007199254740993"
    assert pd.isna(frame.loc[1, "order_id"])
    assert frame.loc[2, "order_id"] == "5"
    values, data_type = _upload_worker_values(frame, "order_id")
    assert values == ["9007199254740993", None, "5"]
    assert data_type == DataTypeChoices.FLOAT.value


@pytest.mark.unit
def test_equal_length_dict_lists_preserve_integer_precision():
    frame = _read_json("data.json", {"a": [9007199254740993, None]})

    assert frame["a"].dtype == object
    assert frame.loc[0, "a"] == "9007199254740993"
    assert pd.isna(frame.loc[1, "a"])
    values, data_type = _upload_worker_values(frame, "a")
    assert values == ["9007199254740993", None]
    assert data_type == DataTypeChoices.FLOAT.value


@pytest.mark.unit
def test_add_rows_strip_map_keeps_preserved_numbers_and_gap_handling():
    frame = _read_json(
        "data.json",
        [
            {"order_id": 9007199254740993, "label": "  first  "},
            {"order_id": None, "label": " second "},
        ],
    )

    stripped = frame.map(
        lambda value: value.strip() if isinstance(value, str) else value
    )
    assert stripped.loc[0, "label"] == "first"
    assert stripped.loc[1, "label"] == "second"

    data_type = determine_data_type(stripped["order_id"])
    values = [
        normalize_cell_value(value, data_type=data_type)
        for value in stripped["order_id"]
    ]

    assert values == ["9007199254740993", None]
    assert data_type == DataTypeChoices.FLOAT.value


@pytest.mark.unit
def test_mixed_integer_and_float_values_keep_exact_strings():
    frame = _read_json(
        "data.json",
        [
            {"score": 9007199254740993},
            {"score": 2.5},
            {"score": 5},
        ],
    )

    assert frame["score"].tolist() == ["9007199254740993", "2.5", "5"]
    values, data_type = _upload_worker_values(frame, "score")
    assert values == ["9007199254740993", "2.5", "5"]
    assert data_type == DataTypeChoices.FLOAT.value


@pytest.mark.unit
def test_complete_integers_and_non_numeric_columns_remain_untouched():
    frame = _read_json(
        "data.json",
        [
            {
                "complete": 1,
                "flag": True,
                "label": "one",
                "nested": {"value": 1},
            },
            {
                "complete": 2,
                "flag": False,
                "label": "two",
                "nested": {"value": 2},
            },
        ],
    )

    assert pd.api.types.is_integer_dtype(frame["complete"])
    assert frame["complete"].tolist() == [1, 2]
    assert pd.api.types.is_bool_dtype(frame["flag"])
    assert frame["flag"].tolist() == [True, False]
    assert frame["label"].tolist() == ["one", "two"]
    assert frame["nested"].tolist() == [{"value": 1}, {"value": 2}]
