"""Dataset file import refusals carry the envelope and keep the legacy 400 body."""

import json
from unittest.mock import Mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status

from model_hub.constants import MAX_FILE_SIZE_MB
from model_hub.models.develop_dataset import Dataset
from model_hub.views.datasets.create import file_upload
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.refusals import is_refusal_body

UPLOAD = "/model-hub/develops/create-dataset-from-local-file/"
ADD_ROWS = "/model-hub/develops/add_rows_from_file/"
ENVELOPE_KEYS = {"type", "kind", "code", "cause", "next"}
LEGACY_KEYS = ("status", "type", "code", "detail", "message", "result")


@pytest.fixture
def no_side_effects(monkeypatch):
    store = Mock(return_value="minio://uploads/records")
    queue = Mock()
    monkeypatch.setattr(file_upload, "upload_file_to_minio", store)
    monkeypatch.setattr(file_upload.process_dataset_from_file, "delay", queue)
    monkeypatch.setattr(file_upload, "log_and_deduct_cost_for_resource_request", None)
    return store, queue


def _upload(auth_client, filename, content, **extra):
    return auth_client.post(
        UPLOAD,
        {
            "new_dataset_name": f"Refusal {filename}",
            "model_type": "GenerativeLLM",
            "source": "build",
            "file": SimpleUploadedFile(filename, content),
            **extra,
        },
        format="multipart",
    )


def _assert_refusal(response, *, kind, code, legacy_message):
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    body = response.json()
    assert is_refusal_body(body)
    error = body["error"]
    assert set(error) == ENVELOPE_KEYS
    assert error["type"] == "refusal"
    assert error["kind"] == kind
    assert error["code"] == code
    assert error["cause"].strip() and error["next"].strip()
    assert "/" not in error["cause"].replace(" MB", "")
    legacy = GeneralMethods().bad_request(legacy_message).data
    for key in LEGACY_KEYS:
        assert body[key] == legacy[key], key
    assert set(body) == set(legacy) | {"error"}
    return error


@pytest.mark.django_db
def test_unsupported_file_type_is_an_input_refusal(auth_client, no_side_effects):
    response = _upload(auth_client, "records.txt", b"a,b\n1,2\n")

    error = _assert_refusal(
        response,
        kind="input",
        code="DATASET_IMPORT_UNSUPPORTED_FILE",
        legacy_message="Unsupported file format",
    )
    for extension in (".csv", ".json", ".jsonl", ".xls", ".xlsx"):
        assert extension in error["cause"]
    store, queue = no_side_effects
    store.assert_not_called()
    queue.assert_not_called()
    assert not Dataset.no_workspace_objects.filter(name="Refusal records.txt").exists()


@pytest.mark.django_db
def test_oversized_upload_is_a_limit_refusal(auth_client, monkeypatch, no_side_effects):
    from model_hub.validators import dataset_validators

    monkeypatch.setattr(dataset_validators, "MAX_FILE_SIZE_BYTES", 4)

    response = _upload(auth_client, "records.csv", b"a,b\n1,2\n")

    error = _assert_refusal(
        response,
        kind="limit",
        code="DATASET_IMPORT_TOO_LARGE",
        legacy_message=(
            f"File size exceeds the maximum allowed limit of {MAX_FILE_SIZE_MB} MB."
        ),
    )
    assert f"{MAX_FILE_SIZE_MB} MB" in error["cause"]
    no_side_effects[0].assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("roles", "legacy_message"),
    [
        (
            {"missing": "input"},
            "column_roles refers to a column not present in the file.",
        ),
        (
            {"a": "ignore", "b": "tags"},
            "Keep at least one Input, Expected, Metadata or ID column.",
        ),
    ],
)
def test_column_mapping_that_does_not_fit_the_file_is_an_input_refusal(
    auth_client, no_side_effects, roles, legacy_message
):
    response = _upload(
        auth_client,
        "records.csv",
        b"a,b\n1,2\n",
        column_roles=json.dumps(roles),
    )

    error = _assert_refusal(
        response,
        kind="input",
        code="DATASET_IMPORT_MAPPING_INVALID",
        legacy_message=legacy_message,
    )
    # A tenant-chosen column name never reaches the refusal text.
    assert "missing" not in error["cause"] + error["next"]
    no_side_effects[0].assert_not_called()


@pytest.mark.django_db
def test_unreadable_supported_file_stays_a_plain_error(auth_client, no_side_effects):
    response = _upload(auth_client, "records.csv", b"")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not is_refusal_body(response.json())


@pytest.fixture
def target_dataset(user, workspace):
    return Dataset.objects.create(
        name="Refusal rows target",
        organization=user.organization,
        workspace=workspace,
        user=user,
    )


def _add_rows(auth_client, dataset, filename, content):
    return auth_client.post(
        ADD_ROWS,
        {"dataset_id": str(dataset.id), "file": SimpleUploadedFile(filename, content)},
        format="multipart",
    )


@pytest.mark.django_db
def test_add_rows_oversized_file_is_a_limit_refusal(
    auth_client, monkeypatch, target_dataset
):
    import model_hub.constants as constants

    monkeypatch.setattr(constants, "MAX_FILE_SIZE_BYTES", 4)

    response = _add_rows(auth_client, target_dataset, "rows.csv", b"a,b\n1,2\n")

    _assert_refusal(
        response,
        kind="limit",
        code="DATASET_IMPORT_TOO_LARGE",
        legacy_message=f"File size exceeds the {MAX_FILE_SIZE_MB} MB limit",
    )


@pytest.mark.django_db
def test_add_rows_unsupported_file_is_an_input_refusal(auth_client, target_dataset):
    response = _add_rows(auth_client, target_dataset, "rows.txt", b"a,b\n1,2\n")

    _assert_refusal(
        response,
        kind="input",
        code="DATASET_IMPORT_UNSUPPORTED_FILE",
        legacy_message="Unsupported file format",
    )
