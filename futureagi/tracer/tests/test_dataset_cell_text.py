"""How text in any language is stored in a dataset cell filled from a trace."""

from __future__ import annotations

import json

import pytest

from tracer.tasks.dataset import _serialize_cell_value

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize(
    "value",
    [
        "请根据以下内容写一篇文章",
        {"role": "user", "content": "¿Dónde está?"},
        ["naïve"],
    ],
)
def test_any_language_is_stored_as_it_was_written(value):
    stored = _serialize_cell_value(
        value, data_type="json", field_name="input", json_text=True
    )

    assert "\\u" not in stored
    assert json.loads(stored) == value


def test_half_a_character_is_stored_as_its_code():
    stored = _serialize_cell_value(
        "语\ud83d", data_type="json", field_name="input", json_text=True
    )
    assert stored.encode("utf-8") and json.loads(stored) == "语\ud83d"


def test_a_text_column_keeps_it_too():
    stored = _serialize_cell_value({"a": "日本", "b": "語"}, data_type="text")
    assert stored == '{"a": "日本", "b": "語"}'
