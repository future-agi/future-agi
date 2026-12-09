"""Destructive selections reject every unapplied predicate before saving."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import pytest

from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tests.test_dataset_version_save import (
    _save,  # noqa: F401
    _url,
    saved_row,  # noqa: F401
    version_api_dataset,  # noqa: F401
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def _assert_refused(client, saved, filters):
    dataset, column, split, row, old = saved
    dataset.refresh_from_db()
    previous_config = dataset.dataset_config
    previous_updated = dataset.updated_at
    item = DatasetVersion.objects.get(pk=old["id"]).items.get()
    snapshot = (item.input, item.metadata, item.content_hash)
    cells = list(
        Cell.objects.filter(dataset=dataset)
        .order_by("id")
        .values(
            "id",
            "row_id",
            "column_id",
            "value",
        )
    )
    response = client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(column.id),
                    "value": "Must not persist",
                },
                {"op": "add_row", "temp_id": "pending", "cells": {"Question": "New"}},
                {"op": "set_environment", "image": "must-not-persist"},
                {
                    "op": "delete_rows",
                    "selection": {
                        "selected_all_rows": True,
                        "filters": filters,
                        "exclude_row_ids": [],
                    },
                },
            ],
        },
        format="json",
    )
    assert response.status_code == 400, response.data
    assert response.json() == {"status": False, "result": "Invalid selection filters."}
    row.refresh_from_db()
    assert row.deleted is False
    assert Row.all_objects.filter(dataset=dataset).count() == 1
    assert (
        list(
            Cell.objects.filter(dataset=dataset)
            .order_by("id")
            .values(
                "id",
                "row_id",
                "column_id",
                "value",
            )
        )
        == cells
    )
    assert Cell.objects.get(row=row, column=column).value == "Before"
    assert list(row.split_memberships.values_list("split_id", flat=True)) == [split.id]
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    item.refresh_from_db()
    assert (item.input, item.metadata, item.content_hash) == snapshot
    dataset.refresh_from_db()
    assert dataset.dataset_config == previous_config
    assert dataset.updated_at == previous_updated


@pytest.mark.parametrize(
    "kind,op,value",
    [
        ("boolean", "equals", "not-a-boolean"),
        ("boolean", "equals", None),
        ("boolean", "equals", 1),
        ("boolean", "equals", [True]),
        ("boolean", "equals", {"value": True}),
        ("boolean", "contains", True),
        ("boolean", "not_equals", ""),
        ("datetime", "equals", "not-a-date"),
        ("datetime", "not_equals", "2026-02-30 12:00:00"),
        ("datetime", "greater_than", None),
        ("datetime", "less_than", ""),
        ("datetime", "greater_than_or_equal", True),
        ("datetime", "less_than_or_equal", {"date": "2026-05-01 12:00:00"}),
        ("datetime", "equals", ["2026-05-01 12:00:00", "invalid"]),
        ("datetime", "between", []),
        ("datetime", "not_between", [None, ""]),
        ("datetime", "between", ["2026-05-01 12:00:00"]),
        ("datetime", "between", ["invalid", "2026-05-02 12:00:00"]),
        ("datetime", "not_between", ["2026-05-01 12:00:00", "invalid"]),
        ("datetime", "between", [None, "2026-05-02 12:00:00"]),
        ("datetime", "not_between", ["2026-05-01 12:00:00", ""]),
        ("datetime", "between", "2026-05-01 12:00:00"),
        ("datetime", "contains", "2026-05-01 12:00:00"),
        ("number", "equals", "not-a-number"),
        ("number", "equals", "NaN"),
        ("number", "less_than", "Infinity"),
        ("number", "equals", True),
        ("number", "between", [1, "invalid"]),
        ("number", "not_between", [2, 1]),
        ("number", "in", [1, 2]),
        ("text", "in", []),
        ("array", "contains", []),
        ("text", "equals", {"term": "Before"}),
        ("text", "unknown", "Before"),
        ("unsupported", "equals", "Before"),
        ("unsupported", "is_null", None),
        ([], "equals", "Before"),
        ("boolean", ["equals"], True),
    ],
)
def test_malformed_selection_predicates_refuse_all_operations(
    auth_client,
    saved_row,
    kind,
    op,
    value,
):
    dataset, column, _, row, _ = saved_row
    target = Column.objects.create(
        dataset=dataset,
        name="Selection",
        source="OTHERS",
        data_type=kind if kind in ("boolean", "datetime") else "text",
    )
    Cell.objects.create(
        dataset=dataset,
        column=target,
        row=row,
        value="true" if kind == "boolean" else "2026-05-01 12:00:00",
    )
    _assert_refused(
        auth_client,
        saved_row,
        [
            {
                "column_id": str(column.id),
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "Before",
                },
            },
            {
                "column_id": str(target.id),
                "filter_config": {
                    "filter_type": kind,
                    "filter_op": op,
                    "filter_value": value,
                },
            },
        ],
    )


@pytest.mark.parametrize("kind,value", [("boolean", "invalid"), ("number", {})])
def test_nested_predicates_are_validated_even_after_an_empty_selection(
    auth_client,
    saved_row,
    kind,
    value,
):
    dataset, column, _, _, _ = saved_row
    nested = Column.objects.create(
        dataset=dataset,
        name="Nested",
        source="OTHERS",
        data_type="json",
    )
    _assert_refused(
        auth_client,
        saved_row,
        [
            {
                "column_id": str(column.id),
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "No match",
                },
            },
            {
                "column_id": f"{nested.id}::value",
                "filter_config": {
                    "filter_type": kind,
                    "filter_op": "equals",
                    "filter_value": value,
                },
            },
        ],
    )


def test_selection_filter_exceptions_abort_instead_of_using_incoming_rows(
    auth_client,
    saved_row,
    monkeypatch,
):
    from model_hub.views import develop_dataset as views

    def broken_predicate(*args):
        raise ValueError("Predicate could not be applied")

    monkeypatch.setattr(views, "or_text_filter_q", broken_predicate)
    _, column, _, _, _ = saved_row
    _assert_refused(
        auth_client,
        saved_row,
        [
            {
                "column_id": str(column.id),
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "Before",
                },
            }
        ],
    )


@pytest.mark.parametrize(
    "kind,op,value,matching,other",
    [
        ("boolean", "equals", True, "true", "false"),
        ("boolean", "equals", "FALSE", "false", "true"),
        ("boolean", "not_equals", "false", "true", "false"),
        (
            "datetime",
            "equals",
            "2026-05-01 12:00:00",
            "2026-05-01 12:00:00",
            "2026-05-02 12:00:00",
        ),
        (
            "datetime",
            "less_than",
            "2026-05-02 00:00:00",
            "2026-05-01 12:00:00",
            "2026-05-02 12:00:00",
        ),
        (
            "datetime",
            "between",
            ["2026-05-01 00:00:00", "2026-05-01 23:59:59"],
            "2026-05-01 12:00:00",
            "2026-05-02 12:00:00",
        ),
        (
            "datetime",
            "not_between",
            ["2026-05-02 00:00:00", "2026-05-02 23:59:59"],
            "2026-05-01 12:00:00",
            "2026-05-02 12:00:00",
        ),
        ("datetime", "is_null", None, None, "2026-05-02 12:00:00"),
        ("datetime", "is_not_null", None, "2026-05-01 12:00:00", None),
        ("number", "between", [0, "1"], "0.5", "2"),
        ("text", "in", ["matched"], "matched", "other"),
        ("array", "contains", ["matched"], '["matched"]', '["other"]'),
    ],
)
def test_valid_selection_predicates_delete_only_matching_rows(
    auth_client,
    saved_row,
    kind,
    op,
    value,
    matching,
    other,
):
    dataset, _, _, row, old = saved_row
    added = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "add_row",
                "temp_id": "other",
                "cells": {"Question": "Other"},
            }
        ],
    )
    other_id = added["row_id_map"]["other"]
    target = Column.objects.create(
        dataset=dataset,
        name="Selection",
        source="OTHERS",
        data_type="float" if kind == "number" else kind,
    )
    for row_id, cell_value in ((str(row.id), matching), (other_id, other)):
        Cell.objects.create(
            dataset=dataset,
            column=target,
            row_id=row_id,
            value=cell_value,
        )
    saved = _save(
        auth_client,
        dataset,
        added["version"]["id"],
        operations=[
            {
                "op": "delete_rows",
                "selection": {
                    "selected_all_rows": True,
                    "exclude_row_ids": [],
                    "filters": [
                        {
                            "column_id": str(target.id),
                            "filter_config": {
                                "filter_type": kind,
                                "filter_op": op,
                                "filter_value": value,
                            },
                        }
                    ],
                },
            }
        ],
    )
    assert [
        str(key)
        for key in Row.objects.filter(dataset=dataset).values_list(
            "id",
            flat=True,
        )
    ] == [other_id]
    assert saved["version"]["row_count"] == 1
    assert saved["version"]["counts"]["deleted"] == 1
    assert saved["row_id_map"] == {}
    snapshot = DatasetVersion.objects.get(pk=saved["version"]["id"])
    assert snapshot.items.get().metadata["row_id"] == other_id


@pytest.fixture
def numeric_selection_rows(auth_client, saved_row):
    dataset, column, split, row, old = saved_row
    nested = Column.objects.create(
        dataset=dataset,
        name="Nested",
        source="OTHERS",
        data_type="json",
    )
    flat = Column.objects.create(
        dataset=dataset,
        name="Flat",
        source="OTHERS",
        data_type="float",
    )
    saved = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(nested.id),
                "value": {"score": 10},
            },
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(flat.id),
                "value": 10,
            },
            {
                "op": "add_row",
                "temp_id": "other",
                "cells": {
                    "Question": "Other",
                    "Nested": {"score": 20},
                    "Flat": 20,
                },
            },
        ],
    )
    assert saved["version"]["row_count"] == 2
    return (
        (dataset, column, split, row, saved["version"]),
        nested,
        flat,
        saved["row_id_map"]["other"],
    )


def _selection_state(dataset):
    queries = {
        "dataset": Dataset.all_objects.filter(pk=dataset.pk),
        "columns": Column.all_objects.filter(dataset=dataset),
        "rows": Row.all_objects.filter(dataset=dataset),
        "cells": Cell.all_objects.filter(dataset=dataset),
        "splits": DatasetSplit.objects.filter(dataset=dataset),
        "memberships": DatasetSplitMembership.objects.filter(split__dataset=dataset),
        "versions": DatasetVersion.all_objects.filter(dataset=dataset),
        "items": DatasetVersionItem.all_objects.filter(
            dataset_version__dataset=dataset,
        ),
    }
    return {
        name: list(query.order_by("id").values()) for name, query in queries.items()
    }


@pytest.mark.parametrize(
    "op,value",
    [
        ("not_equals", "1_0"),
        ("not_equals", "١٠"),
        ("not_between", ["1_0", "15"]),
        ("not_between", ["10", "1_5"]),
        ("not_between", ["1_0", "1_5"]),
        ("not_between", ["١٠", "15"]),
        ("not_between", ["10", "١٥"]),
    ],
)
@pytest.mark.parametrize("prefilter", [None, "Other", "No match"])
def test_unparseable_nested_numbers_refuse_before_selection_and_persistence(
    auth_client,
    numeric_selection_rows,
    monkeypatch,
    op,
    value,
    prefilter,
):
    from model_hub.views.develop_dataset import GetDatasetTableView

    saved, nested, _, _ = numeric_selection_rows
    dataset, column, split, row, old = saved
    before = _selection_state(dataset)
    resolved = []
    apply_filters = GetDatasetTableView._apply_filters

    def track_selection(self, *args, **kwargs):
        resolved.append(True)
        return apply_filters(self, *args, **kwargs)

    monkeypatch.setattr(GetDatasetTableView, "_apply_filters", track_selection)
    filters = []
    if prefilter is not None:
        filters.append(
            {
                "column_id": str(column.id),
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": prefilter,
                },
            }
        )
    filters.append(
        {
            "column_id": f"{nested.id}::score",
            "filter_config": {
                "filter_type": "number",
                "filter_op": op,
                "filter_value": value,
            },
        }
    )
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(column.id),
                    "value": "Must not persist",
                },
                {
                    "op": "add_row",
                    "temp_id": "pending",
                    "cells": {"Question": "New"},
                    "split_names": ["Must not persist"],
                },
                {
                    "op": "set_splits",
                    "row_ids": [str(row.id)],
                    "add": [],
                    "remove": [str(split.id)],
                },
                {
                    "op": "set_row_metadata",
                    "row_id": str(row.id),
                    "metadata": {"note": "Must not persist"},
                },
                {"op": "set_environment", "image": "must-not-persist"},
                {
                    "op": "delete_rows",
                    "selection": {
                        "selected_all_rows": True,
                        "filters": filters,
                        "exclude_row_ids": [],
                    },
                },
            ],
        },
        format="json",
    )
    assert response.status_code == 400, response.data
    assert response.json() == {"status": False, "result": "Invalid selection filters."}
    assert resolved == []
    assert _selection_state(dataset) == before
    assert Row.objects.filter(dataset=dataset).count() == 2
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 3


@pytest.mark.parametrize(
    "nested_path,op,value",
    [
        (True, "not_equals", 10),
        (True, "not_equals", 10.0),
        (True, "not_equals", "  +1e1  "),
        (True, "not_equals", ".1e2"),
        (True, "not_between", [10, 15.0]),
        (True, "not_between", ["10.", "+1.5e1"]),
        (False, "not_equals", "1_0"),
        (False, "not_between", ["1_0", "1_5"]),
    ],
)
def test_numeric_selection_keeps_reader_specific_valid_operands(
    auth_client,
    numeric_selection_rows,
    nested_path,
    op,
    value,
):
    saved, nested, flat, other_id = numeric_selection_rows
    dataset, _, _, row, old = saved
    result = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "delete_rows",
                "selection": {
                    "selected_all_rows": True,
                    "exclude_row_ids": [],
                    "filters": [
                        {
                            "column_id": f"{nested.id}::score"
                            if nested_path
                            else str(flat.id),
                            "filter_config": {
                                "filter_type": "number",
                                "filter_op": op,
                                "filter_value": value,
                            },
                        }
                    ],
                },
            }
        ],
    )
    assert list(
        Row.objects.filter(dataset=dataset).values_list(
            "id",
            flat=True,
        )
    ) == [row.id]
    assert Row.all_objects.get(pk=other_id).deleted is True
    assert result["version"]["row_count"] == 1
    assert result["version"]["counts"]["deleted"] == 1
    assert result["row_id_map"] == {}
    snapshot = DatasetVersion.objects.get(pk=result["version"]["id"])
    assert snapshot.items.get().metadata["row_id"] == str(row.id)
