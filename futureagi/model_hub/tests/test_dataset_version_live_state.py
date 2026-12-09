"""Save admission, live readback, and persistent environment registration."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

from types import SimpleNamespace

import pytest

from model_hub.models.dataset_splits import DatasetSplit
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tests.test_dataset_environments import _settings
from model_hub.tests.test_dataset_version_save import (
    _save,  # noqa: F401
    _url,
    saved_row,  # noqa: F401
    version_api_dataset,  # noqa: F401
)
from model_hub.views import develop_dataset as views

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture(autouse=True)
def default_row_reader(monkeypatch):
    monkeypatch.delenv("DSX_DATASET_ROW_SOURCE_ENABLED", raising=False)


@pytest.fixture
def admission(saved_row, monkeypatch):
    dataset = saved_row[0]
    meter = Dataset.objects.create(
        name="Admission records",
        organization=dataset.organization,
        workspace=dataset.workspace,
        user=dataset.user,
        dataset_config={},
    )
    calls = []

    def admit(**kwargs):
        calls.append(kwargs)

        def save():
            assert entry.status == views.APICallStatusChoices.SUCCESS.value
            meter.refresh_from_db()
            meter.dataset_config = {
                "accepted": meter.dataset_config.get(
                    "accepted",
                    0,
                )
                + 1
            }
            meter.save(update_fields=["dataset_config"])

        entry = SimpleNamespace(status="created", save=save)
        return entry

    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", admit)
    return meter, calls


def test_save_admits_prospective_total_once_and_stale_retry_does_not_repeat(
    auth_client,
    saved_row,
    admission,
):
    dataset, _, _, _, old = saved_row
    meter, calls = admission
    body = {
        "base_version_id": old["id"],
        "operations": [
            {"op": "add_row", "temp_id": "new", "cells": {"Question": "New"}},
        ],
    }
    response = auth_client.post(_url(dataset), body, format="json")
    assert response.status_code == 201
    assert calls == [
        {
            "organization": dataset.organization,
            "api_call_type": views.APICallTypeChoices.ROW_ADD.value,
            "config": {"total_rows": 2},
            "workspace": dataset.workspace,
        }
    ]
    assert auth_client.post(_url(dataset), body, format="json").status_code == 409
    assert len(calls) == 1
    meter.refresh_from_db()
    assert meter.dataset_config == {"accepted": 1}
    assert Row.objects.filter(dataset=dataset).count() == 2


@pytest.mark.parametrize("outcome", ["limited", "unavailable"])
def test_refused_addition_leaves_all_persistent_state_unchanged(
    auth_client,
    saved_row,
    admission,
    monkeypatch,
    outcome,
):
    dataset, column, _, row, old = saved_row
    meter, calls = admission

    def refuse(**kwargs):
        calls.append(kwargs)
        assert not DatasetSplit.objects.filter(dataset=dataset, name="New").exists()
        assert Cell.objects.get(row=row, column=column).value == "Before"
        # A transactional resource adapter may have written before refusing.
        meter.dataset_config = {"attempted": True}
        meter.save(update_fields=["dataset_config"])
        return (
            None
            if outcome == "unavailable"
            else SimpleNamespace(
                status=views.APICallStatusChoices.RESOURCE_LIMIT.value,
            )
        )

    monkeypatch.setattr(views, "ROW_LIMIT_REACHED_MESSAGE", "Row limit reached")
    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", refuse)
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(column.id),
                    "value": "After",
                },
                {"op": "add_row", "cells": {"Question": "New"}, "split_names": ["New"]},
            ],
        },
        format="json",
    )
    assert response.status_code == 429
    assert response.json() == {"status": False, "result": "Row limit reached"}
    meter.refresh_from_db()
    assert meter.dataset_config == {}
    assert calls[0]["config"] == {"total_rows": 2}
    assert Cell.objects.get(row=row, column=column).value == "Before"
    assert Row.objects.filter(dataset=dataset).count() == 1
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    assert not DatasetSplit.objects.filter(dataset=dataset, name="New").exists()


@pytest.mark.parametrize("selected", [True, False])
def test_restore_uses_live_total_and_defers_definition_writes_until_admitted(
    auth_client,
    saved_row,
    monkeypatch,
    selected,
):
    dataset, column, split, row, old = saved_row
    deleted = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "delete_rows",
                "row_ids": [str(row.id)],
            }
        ],
    )["version"]
    split_id = split.pk
    column.delete()
    split.delete()
    calls = []

    def refuse(**kwargs):
        calls.append(kwargs)
        assert not Column.objects.filter(pk=column.pk).exists()
        assert not DatasetSplit.objects.filter(pk=split_id).exists()
        return None

    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", refuse)
    body = (
        {
            "operations": [
                {
                    "op": "restore_rows",
                    "row_ids": [str(row.id)],
                    "from_version": old["id"],
                }
            ]
        }
        if selected
        else {"restore_from": old["id"]}
    )
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": deleted["id"],
            **body,
        },
        format="json",
    )
    assert response.status_code == 429
    assert calls[0]["config"] == {"total_rows": 1}
    assert Row.objects.filter(dataset=dataset).count() == 0
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 3
    recorded = []

    def allow(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status="created", save=lambda: recorded.append(True))

    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", allow)
    restored = _save(auth_client, dataset, deleted["id"], **body)
    assert restored["version"]["row_count"] == 1
    assert [call["config"] for call in calls] == [{"total_rows": 1}] * 2
    assert recorded == [True]
    assert (
        auth_client.post(
            _url(dataset),
            {
                "base_version_id": deleted["id"],
                **body,
            },
            format="json",
        ).status_code
        == 409
    )
    assert len(calls) == 2


def test_edit_only_and_rejected_requests_do_not_invoke_row_admission(
    auth_client,
    saved_row,
    admission,
):
    dataset, column, _, row, old = saved_row
    meter, calls = admission
    rejected = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "tag": "production",
            "operations": [
                {"op": "add_row", "cells": {"Question": "No note"}},
            ],
        },
        format="json",
    )
    assert rejected.status_code == 400
    edited = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(column.id),
                "value": "After",
            }
        ],
    )
    assert edited["version"]["row_count"] == 1
    assert calls == []
    meter.refresh_from_db()
    assert meter.dataset_config == {}


def test_failed_snapshot_rolls_back_admission_and_retry_records_once(
    auth_client,
    saved_row,
    admission,
    monkeypatch,
):
    from model_hub.services import dataset_version_save as service

    dataset, _, _, _, old = saved_row
    meter, calls = admission
    create = service.create_dataset_version

    def fail(**kwargs):
        raise service.SaveError("Snapshot refused")

    monkeypatch.setattr(service, "create_dataset_version", fail)
    body = {
        "base_version_id": old["id"],
        "operations": [
            {"op": "add_row", "cells": {"Question": "New"}},
        ],
    }
    response = auth_client.post(_url(dataset), body, format="json")
    assert response.status_code == 400
    meter.refresh_from_db()
    assert meter.dataset_config == {}
    assert Row.objects.filter(dataset=dataset).count() == 1
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    monkeypatch.setattr(service, "create_dataset_version", create)
    assert auth_client.post(_url(dataset), body, format="json").status_code == 201
    meter.refresh_from_db()
    assert meter.dataset_config == {"accepted": 1}
    assert len(calls) == 2


def test_replacement_checks_final_total_even_without_net_growth(
    auth_client,
    saved_row,
    admission,
):
    dataset, _, _, row, old = saved_row
    _, calls = admission
    _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {"op": "delete_rows", "row_ids": [str(row.id)]},
            {"op": "add_row", "cells": {"Question": "Replacement"}},
        ],
    )
    assert calls[0]["config"] == {"total_rows": 1}


def _live_reads(client, dataset, row_id):
    current = client.post(
        f"/model-hub/develops/{dataset.id}/get-row-data/",
        {"row_id": str(row_id)},
        format="json",
    )
    assert current.status_code == 200, current.data
    table = client.get(f"/model-hub/develops/{dataset.id}/get-dataset-table/")
    assert table.status_code == 200, table.data
    in_table = next(
        r for r in table.json()["result"]["table"] if r["row_id"] == str(row_id)
    )
    canonical = client.get(f"/model-hub/datasets/{dataset.id}/rows/{row_id}/")
    assert canonical.status_code == 200, canonical.data
    return (
        current.json()["result"]["current"]["row_meta"],
        in_table["row_meta"],
        canonical.json()["result"]["row_meta"],
    )


@pytest.mark.parametrize("selected", [True, False])
def test_saved_metadata_tags_and_status_round_trip_through_live_reads_and_restore(
    auth_client,
    saved_row,
    selected,
):
    dataset, _, _, row, old = saved_row
    # A user metadata key named source is data, never server-owned provenance.
    metadata = {"reviewed": True, "source": {"project_id": "user-value"}}
    saved = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {"op": "set_row_metadata", "row_id": str(row.id), "metadata": metadata},
            {"op": "set_tags", "row_ids": [str(row.id)], "add": ["reviewed"]},
            {
                "op": "set_status",
                "row_ids": [str(row.id)],
                "status": "archived",
                "reason": " Retired ",
            },
        ],
    )["version"]
    expected = {
        "metadata": {**metadata, "tags": ["reviewed"]},
        "status": "archived",
        "status_reason": "Retired",
    }
    for read in _live_reads(auth_client, dataset, row.id):
        assert {key: read[key] for key in expected} == expected
        assert "source" not in read
    deleted = _save(
        auth_client,
        dataset,
        saved["id"],
        operations=[
            {
                "op": "delete_rows",
                "row_ids": [str(row.id)],
            }
        ],
    )["version"]
    body = (
        {
            "operations": [
                {
                    "op": "restore_rows",
                    "row_ids": [str(row.id)],
                    "from_version": saved["id"],
                }
            ]
        }
        if selected
        else {"restore_from": saved["id"]}
    )
    _save(auth_client, dataset, deleted["id"], **body)
    restored = Row.objects.get(dataset=dataset)
    for read in _live_reads(auth_client, dataset, restored.id):
        assert {key: read[key] for key in expected} == expected
        assert "source" not in read


def test_environment_save_is_served_by_the_dataset_name_list(
    auth_client,
    saved_row,
):
    dataset, _, _, _, old = saved_row
    environment = {"image": "sandbox:2", "resources": {"cpu": 2, "memory_gb": 4}}
    _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "set_environment",
                **environment,
            }
        ],
    )
    response = auth_client.get("/model-hub/develops/get-datasets-names/")
    assert response.status_code == 200
    record = next(
        d
        for d in response.json()["result"]["datasets"]
        if d["dataset_id"] == str(dataset.id)
    )
    assert record["environment"] == environment


def test_unassigned_custom_environment_remains_registered_and_requires_note(
    auth_client,
    version_api_dataset,
):
    dataset = version_api_dataset
    version = DatasetVersion.objects.create(dataset=dataset)
    for name in ("canary", "preview"):
        response = auth_client.put(
            _settings(dataset),
            {
                "dataset_config": {"environment_labels": [name]},
            },
            format="json",
        )
        assert response.status_code == 200
        assigned = auth_client.patch(
            _url(dataset, version.id),
            {
                "tag": name,
                "note": "Validated",
            },
            format="json",
        )
        assert assigned.status_code == 200
        assert (
            auth_client.patch(
                _url(dataset, version.id),
                {
                    "tag": None,
                },
                format="json",
            ).status_code
            == 200
        )
    history = auth_client.get(_url(dataset)).json()["result"]["versions"][0]
    assert history["labels"] == []
    assert history["environment_labels"] == ["canary", "preview"]
    response = auth_client.patch(
        _url(dataset, version.id),
        {
            "tag": "canary",
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.json()["result"] == "Add a note to move an environment"
    response = auth_client.patch(
        _url(dataset, version.id),
        {
            "tag": "canary",
            "note": "Reassigned",
        },
        format="json",
    )
    assert response.status_code == 200
    assert response.json()["result"]["version"]["labels"] == [
        {"name": "canary", "kind": "environment"},
    ]
    dataset.refresh_from_db()
    assert dataset.dataset_config["environment_labels"] == ["canary", "preview"]


def test_absent_optional_row_guard_allows_save(auth_client, saved_row):
    dataset, _, _, _, old = saved_row
    assert views.log_and_deduct_cost_for_resource_request is None
    result = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "add_row",
                "temp_id": "new",
                "metadata": {"tags": ["imported"]},
                "cells": {"Question": "New"},
                "status": "needs_review",
            }
        ],
    )
    for read in _live_reads(auth_client, dataset, result["row_id_map"]["new"]):
        assert read["metadata"] == {"tags": ["imported"]}
        assert read["status"] == "needs_review"


def test_merging_user_metadata_preserves_status_and_other_keys(
    auth_client,
    saved_row,
):
    dataset, _, _, row, old = saved_row
    saved = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "set_row_metadata",
                "row_id": str(row.id),
                "metadata": {"old": True},
            },
            {"op": "set_status", "row_ids": [str(row.id)], "status": "approved"},
        ],
    )["version"]
    _save(
        auth_client,
        dataset,
        saved["id"],
        operations=[
            {
                "op": "set_row_metadata",
                "row_id": str(row.id),
                "metadata": {"new": True},
            }
        ],
    )
    for read in _live_reads(auth_client, dataset, row.id):
        assert read["metadata"] == {"old": True, "new": True}
        assert read["status"] == "approved"


def test_live_state_projection_is_scoped_and_does_not_replace_provenance(
    auth_client,
    saved_row,
):
    from accounts.models.organization import Organization
    from model_hub.services.dataset_row_state import attach_row_state

    dataset, _, _, row, old = saved_row
    _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "set_row_metadata",
                "row_id": str(row.id),
                "metadata": {"source": {"label": "User data"}},
            }
        ],
    )
    other = Organization.objects.create(name="Other live state organization")
    hidden = Dataset.no_workspace_objects.create(
        name="Other live state",
        organization=other,
        workspace=None,
        user=dataset.user,
    )
    foreign = Row.no_workspace_objects.create(
        dataset=hidden,
        order=0,
        metadata={"metadata": {"private": True}},
    )
    trusted = {"type": "file", "label": "Authoritative import"}
    rows = [
        {"row_id": str(row.id), "row_meta": {"source": trusted}},
        {"row_id": str(foreign.id)},
    ]
    attach_row_state(rows, dataset=dataset)
    assert rows == [
        {
            "row_id": str(row.id),
            "row_meta": {
                "source": trusted,
                "metadata": {"source": {"label": "User data"}},
            },
        },
        {"row_id": str(foreign.id)},
    ]
    response = auth_client.post(
        f"/model-hub/develops/{hidden.id}/get-row-data/",
        {"row_id": str(foreign.id)},
        format="json",
    )
    assert response.status_code == 404
    assert "private" not in str(response.data)
