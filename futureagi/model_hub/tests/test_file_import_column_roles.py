"""Import roles: pure planning, serializer contract and database publication.

The non-database cases can run with an isolated Django settings.configure and
pytest --noconftest. Database cases require the application's approved rig.
"""

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import serializers

ROLES = {
    "ticket": "id",
    "question": "input",
    "answer": "expected",
    "locale": "metadata",
    "labels": "tags",
    "partition": "split",
    "private": "ignore",
}
RECORDS = [
    {
        "ticket": "007",
        "question": "old",
        "answer": "old",
        "locale": "en",
        "labels": "old",
        "partition": "train",
        "private": "hidden",
    },
    {
        "ticket": "042",
        "question": "second",
        "answer": "B",
        "locale": "fr",
        "labels": "blue|green",
        "partition": "test",
        "private": "hidden",
    },
    {
        "ticket": "007",
        "question": "latest",
        "answer": "A",
        "locale": "en",
        "labels": "red; blue,red",
        "partition": "train",
        "private": "hidden",
    },
]
UPLOAD = "/model-hub/develops/create-dataset-from-local-file/"


def _service():
    from model_hub.services import file_import_column_roles

    return file_import_column_roles


def test_all_roles_preserve_exact_values_and_last_identifier_wins():
    frame = pd.DataFrame(RECORDS)
    plan = _service().plan_column_roles(frame, ROLES)
    assert plan.frame.columns.tolist() == ["ticket", "question", "answer", "locale"]
    assert plan.frame.values.tolist() == [
        ["042", "second", "B", "fr"],
        ["007", "latest", "A", "en"],
    ]
    assert plan.row_metadata == [{"tags": ["blue", "green"]}, {"tags": ["red", "blue"]}]
    assert plan.split_names == ["test", "train"]
    assert frame.to_dict("records") == RECORDS


def test_omitted_roles_keep_the_legacy_table_unchanged():
    frame = pd.DataFrame({"a": [1, 2], "tags": ["a,b", "c"]})
    plan = _service().plan_column_roles(frame, {})
    assert plan.frame.equals(frame)
    assert plan.row_metadata == [{}, {}]
    assert plan.split_names == [None, None]


def test_blank_ids_never_merge_and_leading_zeroes_are_kept():
    frame = pd.DataFrame({"id": [None, "", "007", "7"], "q": ["a", "b", "c", "d"]})
    plan = _service().plan_column_roles(frame, {"id": "id"})
    assert plan.frame.values.tolist() == frame.values.tolist()


@pytest.mark.parametrize(
    "roles",
    [
        [],
        None,
        "{}",
        {"a": "output"},
        {"a": True},
        {"": "input"},
        {" a": "input"},
        {"a": "id", "b": "id"},
        {"a": "split", "b": "split"},
        {"a": "tags", "b": "tags"},
    ],
)
def test_invalid_role_maps_are_refused(roles):
    with pytest.raises(ValueError):
        _service().validate_column_roles(roles)


@pytest.mark.parametrize(
    "roles", [{"missing": "input"}, {"a": "ignore"}, {"a": "tags"}, {"a": "split"}]
)
def test_invalid_column_selection_is_refused(roles):
    with pytest.raises(ValueError):
        _service().plan_column_roles(pd.DataFrame({"a": ["x"]}), roles)


@pytest.mark.parametrize(
    ("role", "value"),
    [
        ("tags", {"x": 1}),
        ("tags", ["ok", {}]),
        ("tags", "x" * 65),
        ("split", "x" * 31),
        ("split", "none"),
        ("split", "train,test"),
        ("split", "train|test"),
        ("split", "Train"),
        ("split", ["train"]),
        ("id", {"x": 1}),
    ],
)
def test_invalid_special_values_are_refused(role, value):
    with pytest.raises(ValueError):
        _service().plan_column_roles(
            pd.DataFrame({"special": [value], "q": ["ok"]}), {"special": role}
        )


def test_special_metadata_is_bounded():
    with pytest.raises(ValueError):
        _service().plan_column_roles(
            pd.DataFrame({"q": ["a"], "tags": ["|".join(str(i) for i in range(101))]}),
            {"tags": "tags"},
        )
    with pytest.raises(ValueError):
        _service().plan_column_roles(
            pd.DataFrame({"q": ["a"] * 101, "split": [str(i) for i in range(101)]}),
            {"split": "split"},
        )


def test_tag_arrays_and_empty_split_values():
    plan = _service().plan_column_roles(
        pd.DataFrame(
            {
                "q": ["a", "b"],
                "tags": [["red", "blue", "red"], None],
                "split": [None, "  "],
            }
        ),
        {"tags": "tags", "split": "split"},
    )
    assert plan.row_metadata == [{"tags": ["red", "blue"]}, {"tags": []}]
    assert plan.split_names == [None, None]


def _serializer_class():
    # Execute the actual request class, not contracts.py's unrelated imports.
    path = Path(__file__).parents[1] / "serializers" / "contracts.py"
    tree = ast.parse(path.read_text())
    names = {"CreateDatasetFromLocalFileRequestSerializer"}
    body = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name in names
    ]
    from enum import Enum

    class ModelTypes(Enum):
        GENERATIVE_LLM = "GenerativeLLM"

        @staticmethod
        def coerce_value(value):
            return value

    namespace = {
        "serializers": serializers,
        "ModelTypes": ModelTypes,
        "validate_column_roles": _service().validate_column_roles,
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    return namespace["CreateDatasetFromLocalFileRequestSerializer"]


def test_request_contract_declares_and_validates_role_json():
    field = _serializer_class()().fields["column_roles"]
    assert not field.required
    assert isinstance(field, serializers.JSONField)
    instance = _serializer_class()()
    assert instance.validate_column_roles(ROLES) == ROLES
    with pytest.raises(serializers.ValidationError):
        instance.validate_column_roles({"a": "unknown"})


def test_multipart_role_json_decodes_without_accepting_unknown_roles():
    from django.http import QueryDict

    data = QueryDict(mutable=True)
    data["file"] = SimpleUploadedFile("rows.csv", b"q\nhello\n")
    data["column_roles"] = json.dumps({"q": "input"})
    request = _serializer_class()(data=data)
    assert request.is_valid(), request.errors
    assert request.validated_data["column_roles"] == {"q": "input"}
    data["column_roles"] = json.dumps({"q": "unknown"})
    invalid = _serializer_class()(data=data)
    assert not invalid.is_valid()
    assert "column_roles" in invalid.errors


def test_actual_worker_wires_roles_types_and_redelivery_without_runtime_imports(
    tmp_path,
):
    """Execute the real worker body with storage/ORM ports replaced, not a DB proof."""
    import os
    import uuid
    from contextlib import nullcontext
    from unittest.mock import Mock

    from model_hub.services.file_import_limits import (
        MAX_IMPORT_FILE_BYTES,
        check_import_shape,
        prepare_import_values,
    )

    path = Path(__file__).parents[1] / "views/datasets/create/file_upload.py"
    tree = ast.parse(path.read_text())
    names = {"process_dataset_from_file", "normalize_cell_value"}
    functions = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    for node in functions:
        node.decorator_list = []
    dataset = SimpleNamespace(
        id=uuid.uuid4(), dataset_config={"column_roles": ROLES}, save=Mock()
    )
    datasets = Mock()
    datasets.select_for_update.return_value.get.return_value = dataset
    columns, rows = [], []
    column_model = Mock(side_effect=lambda **kw: SimpleNamespace(**kw))
    column_model.objects.bulk_create.side_effect = lambda items, **kw: columns.extend(
        items
    )
    row_model = Mock(side_effect=lambda **kw: SimpleNamespace(**kw))
    row_model.objects.bulk_create.side_effect = lambda items, **kw: rows.extend(items)
    downloaded = tmp_path / "worker.json"
    downloaded.write_text(json.dumps(RECORDS))
    download = Mock(return_value=str(downloaded))
    publish_splits = Mock()
    write_cells = Mock(return_value=(4, 0))
    # Put removed columns first so positional type indexing would be wrong.
    frame = pd.DataFrame(RECORDS)[
        ["private", "labels", "partition", "ticket", "question", "answer", "locale"]
    ]
    namespace = {
        "os": os,
        "uuid": uuid,
        "pd": pd,
        "json": json,
        "logger": Mock(),
        "close_old_connections": Mock(),
        "transaction": SimpleNamespace(atomic=nullcontext),
        "Dataset": SimpleNamespace(objects=datasets),
        "Column": column_model,
        "Row": row_model,
        "worker_reader": lambda config: ("preview", None),
        "download_file_from_minio": download,
        "read_previewed_json": lambda *a: (
            frame,
            ["text", "text", "text", "integer", "text", "text", "text"],
            None,
        ),
        "MAX_IMPORT_FILE_BYTES": MAX_IMPORT_FILE_BYTES,
        "check_import_shape": check_import_shape,
        "plan_column_roles": _service().plan_column_roles,
        "publish_import_splits": publish_splits,
        "prepare_import_values": prepare_import_values,
        "MEDIA_COLUMN_TYPES": set(),
        "IMPORT_BATCH_SIZE": 1000,
        "StatusType": SimpleNamespace(RUNNING=SimpleNamespace(value="running")),
        "DataTypeChoices": SimpleNamespace(
            IMAGE=SimpleNamespace(value="image"), AUDIO=SimpleNamespace(value="audio")
        ),
        "SourceChoices": SimpleNamespace(OTHERS=SimpleNamespace(value="others")),
        "handle_columns_bulk": write_cells,
        "_resume_import_media_dispatch": Mock(),
        "activity": SimpleNamespace(in_activity=lambda: False),
    }
    exec(
        compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"),
        namespace,
    )
    worker = namespace["process_dataset_from_file"]
    worker(str(dataset.id), "minio://fixture", "worker.json")
    assert dataset.dataset_config["file_processing_status"] == "completed"
    assert [(c.name, c.data_type) for c in columns] == [
        ("ticket", "integer"),
        ("question", "text"),
        ("answer", "text"),
        ("locale", "text"),
    ]
    assert [dataset.column_config[str(c.id)]["role"] for c in columns] == [
        "id",
        "input",
        "expected",
        "metadata",
    ]
    assert [row.metadata for row in rows] == [
        {"tags": ["blue", "green"]},
        {"tags": ["red", "blue"]},
    ]
    assert write_cells.call_args.args[1] == {
        "ticket": {0: "042", 1: "007"},
        "question": {0: "second", 1: "latest"},
        "answer": {0: "B", 1: "A"},
        "locale": {0: "fr", 1: "en"},
    }
    assert publish_splits.call_args.args[2] == ["test", "train"]
    worker(str(dataset.id), "minio://fixture", "worker.json")
    download.assert_called_once()
    write_cells.assert_called_once()
    publish_splits.assert_called_once()


@pytest.mark.django_db(transaction=True)
def test_upload_publishes_roles_tags_splits_and_exact_cells(
    auth_client, monkeypatch, tmp_path
):
    from model_hub.models.dataset_splits import DatasetSplitMembership
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.views.datasets.create import file_upload

    monkeypatch.setattr(file_upload, "log_and_deduct_cost_for_resource_request", None)
    monkeypatch.setattr(
        file_upload, "upload_file_to_minio", lambda *a, **kw: "minio://fixture"
    )
    monkeypatch.setattr(file_upload.process_dataset_from_file, "delay", lambda *a: None)
    response = auth_client.post(
        UPLOAD,
        {
            "file": SimpleUploadedFile("roles.json", json.dumps(RECORDS).encode()),
            "new_dataset_name": "Role import",
            "column_roles": json.dumps(ROLES),
        },
        format="multipart",
    )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert (result["estimated_rows"], result["estimated_columns"]) == (2, 4)
    dataset = Dataset.objects.get(id=result["dataset_id"])
    assert dataset.dataset_config["column_roles"] == ROLES
    path = tmp_path / "roles.json"
    path.write_text(json.dumps(RECORDS))
    monkeypatch.setattr(file_upload, "download_file_from_minio", lambda *a: str(path))
    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://fixture", "roles.json"
    )
    dataset.refresh_from_db()
    assert dataset.dataset_config["file_processing_status"] == "completed"
    columns = {c.name: c for c in Column.objects.filter(dataset=dataset)}
    assert set(columns) == {"ticket", "question", "answer", "locale"}
    assert {
        name: dataset.column_config[str(col.id)]["role"]
        for name, col in columns.items()
    } == {key: ROLES[key] for key in columns}
    rows = list(Row.objects.filter(dataset=dataset).order_by("order"))
    assert [row.metadata for row in rows] == [
        {"tags": ["blue", "green"]},
        {"tags": ["red", "blue"]},
    ]
    assert [
        Cell.objects.get(row=row, column=columns["question"]).value for row in rows
    ] == ["second", "latest"]
    assert list(
        DatasetSplitMembership.objects.filter(row__in=rows)
        .order_by("row__order")
        .values_list("split__name", flat=True)
    ) == ["test", "train"]
    # Redelivery cannot create extra rows, columns or memberships.
    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id), "minio://fixture", "roles.json"
    )
    assert Row.objects.filter(dataset=dataset).count() == 2
    assert DatasetSplitMembership.objects.filter(row__dataset=dataset).count() == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "roles",
    [{"missing": "input"}, {"question": "id", "answer": "id"}, {"question": "invalid"}],
)
def test_api_refuses_invalid_roles_before_storage(auth_client, monkeypatch, roles):
    from unittest.mock import Mock

    from model_hub.views.datasets.create import file_upload

    storage = Mock()
    monkeypatch.setattr(file_upload, "upload_file_to_minio", storage)
    response = auth_client.post(
        UPLOAD,
        {
            "file": SimpleUploadedFile("rows.json", json.dumps(RECORDS).encode()),
            "column_roles": json.dumps(roles),
        },
        format="multipart",
    )
    assert response.status_code == 400
    storage.assert_not_called()


@pytest.mark.django_db
def test_foreign_dataset_role_reads_and_writes_are_not_found(
    auth_client, organization, workspace, user
):
    from accounts.models import Workspace
    from model_hub.models.develop_dataset import Dataset
    from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _tenant

    foreign_actor = _tenant("role-foreign")
    foreign = Dataset.no_workspace_objects.create(
        name="Private roles",
        organization=foreign_actor["org"],
        workspace=foreign_actor["workspace"],
        user=foreign_actor["user"],
        dataset_config={
            "column_roles": {"question": "input"},
            "dataset_source_local": True,
        },
    )
    local_other_workspace = Workspace.objects.create(
        name="Separate role workspace", organization=organization, created_by=user
    )
    separate = Dataset.no_workspace_objects.create(
        name="Separate roles",
        organization=organization,
        workspace=local_other_workspace,
        user=user,
    )
    for dataset in (foreign, separate):
        response = auth_client.get(
            f"/model-hub/develops/dataset-creation-progress/{dataset.id}/"
        )
        assert response.status_code == 404
        response = auth_client.put(
            f"/model-hub/develops/{dataset.id}/edit_dataset_behavior/",
            {"column_config": {}},
            format="json",
        )
        assert response.status_code == 404
        dataset.refresh_from_db()
        assert dataset.column_config == {}
