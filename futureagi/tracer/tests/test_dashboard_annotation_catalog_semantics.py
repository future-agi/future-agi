"""Unit tests for annotation metric type and role semantics in dashboard catalog."""

from __future__ import annotations

import pytest

from tracer.services.dashboard_metrics_catalog import (
    _annotate_metric_roles,
    _annotation_label_metric_entry,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("label_type", "expected_type"),
    [
        ("categorical", "string"),
        ("choice", "string"),
        ("thumbs_up_down", "string"),
        ("text", "string"),
        ("TEXT", "string"),
        ("numeric", "number"),
        ("star", "number"),
    ],
)
def test_annotation_label_metric_entry_sets_value_type_and_keeps_metric_role(
    label_type: str,
    expected_type: str,
) -> None:
    entry = _annotation_label_metric_entry(
        {"id": "label-1", "name": "Quality", "type": label_type}
    )

    assert entry["type"] == expected_type
    [annotated] = _annotate_metric_roles([entry])
    assert annotated["role"] == "metric"


def test_non_annotation_string_entries_remain_dimensions() -> None:
    entries = _annotate_metric_roles(
        [
            {
                "name": "model",
                "category": "system_metric",
                "type": "string",
            },
            {
                "name": "env",
                "category": "custom_attribute",
                "type": "string",
            },
            {
                "name": "label-cat",
                "category": "annotation_metric",
                "type": "string",
            },
            {
                "name": "flag",
                "category": "annotation_metric",
                "type": "string",
                "role": "dimension",
            },
        ]
    )

    assert [e["role"] for e in entries] == [
        "dimension",
        "dimension",
        "metric",
        "dimension",
    ]
