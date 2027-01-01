"""Tests for bounded durable file-import media dispatch and operator redrive."""

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.management import call_command, get_commands
from django.core.management.base import CommandError
from django.utils import timezone

from model_hub.models.develop_dataset import Dataset
from model_hub.services.file_media_dispatch import (
    MAX_MEDIA_DISPATCH_AGE,
    MAX_MEDIA_DISPATCH_ATTEMPTS,
    dispatch_import_media,
)
from model_hub.views.datasets.create import file_upload

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def pending_dataset(organization, workspace, user):
    return Dataset.objects.create(
        name="Pending Media Dispatch Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type="GenerativeLLM",
        dataset_config={
            "dataset_source_local": True,
            "file_processing_status": "completed",
            "file_processing_completed_at": timezone.now().isoformat(),
            "file_media_dispatch_status": "pending",
            "original_filename": "media.csv",
            "file_url": "minio://media.csv",
        },
    )


def _progress_url(dataset: Dataset) -> str:
    return f"/model-hub/develops/dataset-creation-progress/{dataset.id}/"


def _config(dataset: Dataset) -> dict:
    dataset.refresh_from_db()
    return dict(dataset.dataset_config or {})


def _run_redelivery(dataset: Dataset) -> None:
    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id),
        "minio://media.csv",
        "media.csv",
    )


def _fail_dispatch(dataset: Dataset, exception: Exception) -> None:
    with patch.object(
        file_upload.process_media_uploads, "delay", side_effect=exception
    ):
        with pytest.raises(type(exception)):
            _run_redelivery(dataset)


def _operator_retry(dataset: Dataset, organization_id=None) -> None:
    assert "retry_dataset_media_dispatch" in get_commands()
    call_command(
        "retry_dataset_media_dispatch",
        dataset_id=str(dataset.id),
        org_id=str(organization_id or dataset.organization_id),
        stdout=StringIO(),
    )


def test_each_failure_records_attempt_and_only_exception_class(pending_dataset):
    for attempt, exception in enumerate(
        [
            RuntimeError("private-address-and-token"),
            TimeoutError("private-file-url"),
        ],
        1,
    ):
        _fail_dispatch(pending_dataset, exception)
        state = _config(pending_dataset)
        assert state.get("file_media_dispatch_attempts") == attempt
        assert state.get("file_media_dispatch_total_failures") == attempt
        assert (
            state.get("file_media_dispatch_last_error_class")
            == type(exception).__name__
        )
        assert state.get("file_media_dispatch_first_failed_at")
        assert state["file_media_dispatch_status"] == "pending"
        assert "private-" not in json.dumps(state)
        assert state["file_processing_status"] == "completed"


def test_three_failures_exhaust_budget_and_redelivery_does_not_dispatch(
    pending_dataset,
):
    assert MAX_MEDIA_DISPATCH_ATTEMPTS == 3
    for _ in range(MAX_MEDIA_DISPATCH_ATTEMPTS):
        _fail_dispatch(pending_dataset, RuntimeError("private-detail"))

    state = _config(pending_dataset)
    assert state["file_media_dispatch_status"] == "failed"
    assert state.get("file_media_dispatch_attempts") == 3

    with patch.object(file_upload.process_media_uploads, "delay") as dispatch:
        _run_redelivery(pending_dataset)
    dispatch.assert_not_called()


@pytest.mark.parametrize("via", ["progress", "redelivery"])
def test_stale_pending_reaches_visible_failed_without_another_dispatch(
    pending_dataset, auth_client, via
):
    pending_dataset.dataset_config.update(
        file_media_dispatch_attempts=1,
        file_media_dispatch_first_failed_at=(
            timezone.now() - timedelta(hours=24)
        ).isoformat(),
        file_media_dispatch_last_error_class="RuntimeError",
    )
    pending_dataset.save(update_fields=["dataset_config"])

    with patch.object(file_upload.process_media_uploads, "delay") as dispatch:
        if via == "redelivery":
            _run_redelivery(pending_dataset)
        response = auth_client.get(_progress_url(pending_dataset))

    dispatch.assert_not_called()
    assert response.status_code == 200, response.data
    assert _config(pending_dataset)["file_media_dispatch_status"] == "failed"
    result = response.data["result"]
    assert result.get("media_dispatch_status") == "failed"
    assert result.get("media_processing_message") == "Media processing failed"
    assert result.get("media_dispatch_attempts") == 1
    assert result.get("media_dispatch_last_error_class") == "RuntimeError"
    assert result["processing_status"] == "completed"


def test_fresh_pending_status_never_schedules_on_get(pending_dataset, auth_client):
    with patch.object(file_upload.process_media_uploads, "delay") as dispatch:
        response = auth_client.get(_progress_url(pending_dataset))

    assert response.status_code == 200
    assert response.data["result"].get("media_dispatch_status") == "pending"
    dispatch.assert_not_called()


@pytest.mark.parametrize("elapsed,expected", [(86399, "pending"), (86400, "failed")])
def test_named_age_bound_at_exact_boundary(
    pending_dataset, auth_client, monkeypatch, elapsed, expected
):
    assert MAX_MEDIA_DISPATCH_AGE == timedelta(hours=24)
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    pending_dataset.dataset_config["file_media_dispatch_first_failed_at"] = (
        now - timedelta(seconds=elapsed)
    ).isoformat()
    pending_dataset.save(update_fields=["dataset_config"])

    response = auth_client.get(_progress_url(pending_dataset))
    assert response.status_code == 200
    assert response.data["result"]["media_dispatch_status"] == expected


def test_operator_redrive_resets_budget_records_retry_and_dispatches_once(
    pending_dataset,
):
    pending_dataset.dataset_config.update(
        file_media_dispatch_status="failed",
        file_media_dispatch_attempts=3,
        file_media_dispatch_total_failures=3,
        file_media_dispatch_first_failed_at=(
            timezone.now() - timedelta(days=2)
        ).isoformat(),
        file_media_dispatch_last_error_class="RuntimeError",
    )
    pending_dataset.save(update_fields=["dataset_config"])

    with patch.object(file_upload.process_media_uploads, "delay") as dispatch:
        _operator_retry(pending_dataset)
        dispatch.assert_called_once_with(str(pending_dataset.id))
        with pytest.raises(CommandError):
            _operator_retry(pending_dataset)

    state = _config(pending_dataset)
    assert state["file_media_dispatch_status"] == "dispatched"
    assert state["file_media_dispatch_attempts"] == 0
    assert state["file_media_dispatch_total_failures"] == 3
    assert state.get("file_media_dispatch_retrigger_count") == 1
    assert state.get("file_media_dispatch_last_retriggered_at")
    assert state["file_media_dispatch_last_error_class"] == "RuntimeError"


def test_operator_retry_failure_redacts_exception_message_and_tracks_history(
    pending_dataset,
):
    pending_dataset.dataset_config.update(
        file_media_dispatch_status="failed",
        file_media_dispatch_attempts=3,
        file_media_dispatch_total_failures=3,
    )
    pending_dataset.save(update_fields=["dataset_config"])

    with patch.object(
        file_upload.process_media_uploads,
        "delay",
        side_effect=TimeoutError("private-signed-url"),
    ) as dispatch:
        with pytest.raises(CommandError) as error:
            _operator_retry(pending_dataset)

    dispatch.assert_called_once()
    assert "private-signed-url" not in str(error.value)
    state = _config(pending_dataset)
    assert state["file_media_dispatch_status"] == "pending"
    assert state["file_media_dispatch_attempts"] == 1
    assert state["file_media_dispatch_total_failures"] == 4
    assert state["file_media_dispatch_last_error_class"] == "TimeoutError"
    assert state["file_media_dispatch_retrigger_count"] == 1


def test_dispatch_and_operator_retry_reject_foreign_org(pending_dataset):
    foreign_org_id = uuid4()
    with patch.object(file_upload.process_media_uploads, "delay") as dispatch:
        with pytest.raises(Dataset.DoesNotExist):
            dispatch_import_media(
                pending_dataset.id,
                foreign_org_id,
                file_upload.process_media_uploads.delay,
            )
        with pytest.raises(CommandError):
            _operator_retry(pending_dataset, organization_id=foreign_org_id)
    dispatch.assert_not_called()
