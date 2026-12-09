"""Saved import context and live-table selection predicates survive version Save."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import json

import pytest

from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.dataset_versions import DatasetVersion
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


def _reads(client, dataset, row_id):
    table = client.get(f"/model-hub/develops/{dataset.id}/get-dataset-table/")
    assert table.status_code == 200, table.data
    detail = client.post(
        f"/model-hub/develops/{dataset.id}/get-row-data/",
        {"row_id": row_id},
        format="json",
    )
    assert detail.status_code == 200, detail.data
    canonical = client.get(f"/model-hub/datasets/{dataset.id}/rows/{row_id}/")
    assert canonical.status_code == 200, canonical.data
    return (
        next(r for r in table.json()["result"]["table"] if r["row_id"] == row_id),
        detail.json()["result"]["current"],
        canonical.json()["result"],
    )


@pytest.mark.parametrize("selected", [True, False])
@pytest.mark.parametrize(
    "expected_source",
    [
        "human_correction",
        {"kind": "human_correction", "note": "Reviewed"},
    ],
)
def test_import_context_survives_save_pending_clear_and_both_restore_modes(
    auth_client,
    saved_row,
    monkeypatch,
    selected,
    expected_source,
):
    monkeypatch.delenv("DSX_DATASET_ROW_SOURCE_ENABLED", raising=False)
    dataset, _, _, _, old = saved_row
    production = {
        "outcome": "fail",
        "criterion": "Resolution",
        "reason": "Unresolved",
        "failing_turn": 2,
        "reply": "Try again",
        "template_id": "resolution",
    }
    content = {"turns": [{"role": "user", "content": "Help"}], "resolved": False}
    metadata = {"source": {"label": "User metadata"}, "tags": ["imported"]}
    pending = [
        {
            "op": "add_row",
            "temp_id": "imp-session",
            "cells": {"Question": "Help"},
            "kind": "conversation",
            "production": production,
            "content": content,
            "expected_source": expected_source,
            "metadata": metadata,
            "source": {"type": "session", "session_id": "not-authoritative"},
        }
    ]
    saved = _save(auth_client, dataset, old["id"], operations=pending)
    row_id = saved["row_id_map"]["imp-session"]
    pending.clear()  # Refetched responses below have no pending overlay to fill gaps.
    expected = {
        "kind": "conversation",
        "content": content,
        "expected_source": (
            {"kind": expected_source}
            if isinstance(expected_source, str)
            else expected_source
        ),
    }

    def assert_context(key):
        for read in _reads(auth_client, dataset, key):
            assert {field: read[field] for field in expected} == expected
            assert read["row_meta"]["production"] == production
            assert read["row_meta"]["metadata"] == metadata
            assert "source" not in read["row_meta"]
            assert "cell_sources" not in read["row_meta"]

    assert_context(row_id)
    snapshot = DatasetVersion.objects.get(pk=saved["version"]["id"]).items.get(
        metadata__row_id=row_id,
    )
    snapshot_state = snapshot.metadata["metadata"]
    assert {field: snapshot_state[field] for field in expected} == expected
    assert snapshot_state["production"] == production
    deleted = _save(
        auth_client,
        dataset,
        saved["version"]["id"],
        operations=[
            {
                "op": "delete_rows",
                "row_ids": [row_id],
            }
        ],
    )["version"]
    body = (
        {
            "operations": [
                {
                    "op": "restore_rows",
                    "row_ids": [row_id],
                    "from_version": saved["version"]["id"],
                }
            ]
        }
        if selected
        else {"restore_from": saved["version"]["id"]}
    )
    _save(auth_client, dataset, deleted["id"], **body)
    restored = Row.objects.get(dataset=dataset, metadata__kind="conversation")
    assert (str(restored.id) == row_id) is selected
    assert_context(str(restored.id))
    snapshot.refresh_from_db()
    assert snapshot.metadata["metadata"] == snapshot_state


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", {}),
        ("kind", 3),
        ("kind", ""),
        ("production", []),
        ("production", {"reason": {"nested": True}}),
        ("production", {"failing_turn": True}),
        ("expected_source", []),
        ("expected_source", {"kind": {}}),
        ("expected_source", {}),
        ("content", []),
    ],
)
def test_invalid_import_context_refuses_the_whole_save(
    auth_client,
    saved_row,
    field,
    value,
):
    dataset, column, _, row, old = saved_row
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
                {"op": "add_row", "cells": {"Question": "New"}, field: value},
            ],
        },
        format="json",
    )
    assert response.status_code == 400
    assert Cell.objects.get(row=row, column=column).value == "Before"
    assert Row.objects.filter(dataset=dataset).count() == 1
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2


def test_context_projection_validates_old_state_and_keeps_trusted_source(saved_row):
    from model_hub.services.dataset_row_state import attach_row_state

    dataset, _, _, row, _ = saved_row
    row.metadata = {
        "kind": [],
        "production": "invalid",
        "expected_source": {"kind": []},
        "content": {"prompt": "Preserved"},
        "source": {"label": "Untrusted"},
    }
    row.save(update_fields=["metadata"])
    trusted = {"type": "file", "label": "Authoritative"}
    rows = [{"row_id": str(row.id), "row_meta": {"source": trusted}}]
    attach_row_state(rows, dataset=dataset)
    assert rows == [
        {
            "row_id": str(row.id),
            "content": {"prompt": "Preserved"},
            "row_meta": {"source": trusted, "metadata": {}},
        }
    ]
    hidden = Dataset.objects.create(
        name="Other dataset",
        organization=dataset.organization,
        workspace=dataset.workspace,
        user=dataset.user,
    )
    other = [{"row_id": str(row.id)}]
    attach_row_state(other, dataset=hidden)
    assert other == [{"row_id": str(row.id)}]


def test_selection_delete_accepts_exact_change_set_store_payload(
    auth_client,
    saved_row,
):
    dataset, _, _, row, old = saved_row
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
                    "filters": [],
                },
            }
        ],
    )
    assert result["version"]["row_count"] == 0
    assert result["version"]["counts"]["deleted"] == 1
    assert not Row.objects.filter(pk=row.id).exists()


@pytest.mark.parametrize("value", [False, "true", 1, None, []])
def test_selection_all_flag_must_be_literal_true(auth_client, saved_row, value):
    dataset, _, _, row, old = saved_row
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "operations": [
                {
                    "op": "delete_rows",
                    "selection": {
                        "selected_all_rows": value,
                        "exclude_row_ids": [],
                        "filters": [],
                    },
                }
            ],
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.json() == {"status": False, "result": "Invalid row selection."}
    assert Row.objects.filter(pk=row.id).exists()
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2


@pytest.fixture
def evaluated_rows(auth_client, saved_row):
    dataset, column, _, row, old = saved_row
    added = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {"op": "add_row", "temp_id": name, "cells": {"Question": name}}
            for name in ("other-failure", "excluded", "passing", "error")
        ],
    )
    ids = [
        str(row.id),
        *[
            added["row_id_map"][name]
            for name in (
                "other-failure",
                "excluded",
                "passing",
                "error",
            )
        ],
    ]
    quality, safety, score = [
        Column.objects.create(
            dataset=dataset,
            name=name,
            source=SourceChoices.EVALUATION.value,
            data_type=kind,
        )
        for name, kind in (
            ("Quality", "boolean"),
            ("Safety", "boolean"),
            ("Score", "float"),
        )
    ]
    for evaluation, values in (
        (quality, ["Failed", "Passed", "false", "Passed", "Failed"]),
        (safety, ["Passed", "Failed", "false", "Passed", "Passed"]),
        (score, ["0.2", "0.8", "0.1", "0.9", "0.9"]),
    ):
        for row_id, value in zip(ids, values, strict=True):
            Cell.objects.create(
                dataset=dataset,
                column=evaluation,
                row_id=row_id,
                value=value,
                status=(
                    CellStatus.ERROR.value
                    if row_id == ids[4]
                    else CellStatus.PASS.value
                ),
            )
    return dataset, column, ids, quality, safety, score, added["version"]


@pytest.mark.parametrize("predicate", ["failed", "selected", "evaluation"])
def test_selection_matches_live_filters_with_exclusions_and_mixed_operations(
    auth_client,
    evaluated_rows,
    predicate,
):
    dataset, column, ids, quality, _, score, base = evaluated_rows
    filters = [
        {
            "column_id": {
                "failed": "system:row_failed",
                "selected": "system:row_failed_in",
                "evaluation": str(score.id),
            }[predicate],
            "filter_config": {
                "filter_type": {
                    "failed": "boolean",
                    "selected": "categorical",
                    "evaluation": "number",
                }[predicate],
                "filter_op": {
                    "failed": "equals",
                    "selected": "in",
                    "evaluation": "less_than",
                }[predicate],
                "filter_value": {
                    "failed": True,
                    "selected": [str(quality.id)],
                    "evaluation": 0.5,
                }[predicate],
            },
        }
    ]
    matching = [ids[0], ids[1], ids[2]] if predicate == "failed" else [ids[0], ids[2]]
    table = auth_client.get(
        f"/model-hub/develops/{dataset.id}/get-dataset-table/",
        {"filters": json.dumps(filters)},
    )
    assert table.status_code == 200, table.data
    assert [r["row_id"] for r in table.json()["result"]["table"]] == matching
    saved = _save(
        auth_client,
        dataset,
        base["id"],
        operations=[
            {
                "op": "update_cell",
                "row_id": ids[3],
                "column_id": str(column.id),
                "value": "Updated",
            },
            {"op": "add_row", "temp_id": "new", "cells": {"Question": "New"}},
            {
                "op": "delete_rows",
                "selection": {
                    "selected_all_rows": True,
                    "filters": filters,
                    "exclude_row_ids": [ids[2]],
                },
            },
        ],
    )
    removed = set(matching) - {ids[2]}
    remaining = set(ids) - removed | {saved["row_id_map"]["new"]}
    assert {
        str(key)
        for key in Row.objects.filter(dataset=dataset).values_list(
            "id",
            flat=True,
        )
    } == remaining
    assert saved["version"]["row_count"] == len(remaining)
    assert saved["version"]["counts"]["deleted"] == len(removed)
    assert Cell.objects.get(row_id=ids[3], column=column).value == "Updated"
    snapshot = DatasetVersion.objects.get(pk=saved["version"]["id"])
    assert [c["id"] for c in snapshot.metadata["columns"]] == [str(column.id)]
    for item in snapshot.items.all():
        assert set(item.input["values"]) == {str(column.id)}


@pytest.mark.parametrize(
    "kind,selected_evaluator",
    [
        ("foreign", True),
        ("foreign", False),
        ("hidden", True),
        ("hidden", False),
        ("deleted", True),
        ("deleted", False),
        ("input", True),
    ],
)
def test_ineligible_selection_columns_refuse_mixed_save_atomically(
    auth_client,
    evaluated_rows,
    kind,
    selected_evaluator,
):
    dataset, column, ids, quality, _, _, base = evaluated_rows
    target = column
    if kind in ("hidden", "deleted"):
        target = Column.objects.create(
            dataset=dataset,
            name="Unavailable",
            data_type="boolean",
            source=(
                SourceChoices.EXPERIMENT_EVALUATION.value
                if kind == "hidden"
                else SourceChoices.EVALUATION.value
            ),
            deleted=kind == "deleted",
        )
    elif kind == "foreign":
        from accounts.models.organization import Organization

        other = Organization.objects.create(name="Other selection organization")
        foreign = Dataset.no_workspace_objects.create(
            name="Foreign selection",
            organization=other,
            workspace=None,
            user=dataset.user,
        )
        target = Column.no_workspace_objects.create(
            dataset=foreign,
            name="Foreign",
            data_type="boolean",
            source=SourceChoices.EVALUATION.value,
        )
    predicate = {
        "column_id": "system:row_failed_in" if selected_evaluator else str(target.id),
        "filter_config": {
            "filter_type": "categorical" if selected_evaluator else "text",
            "filter_op": "in" if selected_evaluator else "equals",
            "filter_value": [str(target.id)] if selected_evaluator else "Failed",
        },
    }
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": base["id"],
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": ids[0],
                    "column_id": str(column.id),
                    "value": "Must not persist",
                },
                {
                    "op": "delete_rows",
                    "selection": {
                        "selected_all_rows": True,
                        "filters": [predicate],
                        "exclude_row_ids": [],
                    },
                },
            ],
        },
        format="json",
    )
    assert response.status_code == 400
    assert Cell.objects.get(row_id=ids[0], column=column).value == "Before"
    assert Row.objects.filter(dataset=dataset).count() == 5
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 3
    assert Cell.objects.filter(column=quality).count() == 5
