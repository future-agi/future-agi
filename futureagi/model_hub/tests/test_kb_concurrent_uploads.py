"""Tests for concurrent knowledge-base file uploads and status serialization."""

import json
import threading
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status
from temporalio.exceptions import WorkflowAlreadyStartedError

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from model_hub.tasks.develop_dataset import ingest_files_to_s3
from model_hub.utils.kb_helpers import (
    cancel_kb_ingestion_workflow,
    get_kb_workflow_id,
    schedule_kb_ingestion_on_commit,
    update_kb_status_from_files,
)
from model_hub.views.develop_dataset import CreateKnowledgeBaseView

FIRST_BATCH = {"file-1": {"name": "a.txt", "extension": "txt"}}
SECOND_BATCH = {
    "file-2": {"name": "b.txt", "extension": "txt"},
    "file-3": {"name": "c.txt", "extension": "txt"},
}
THIRD_BATCH = {"file-4": {"name": "d.txt", "extension": "txt"}}


class FakeTemporal:
    """In-memory stand-in that rejects starting an already-running workflow ID."""

    def __init__(self):
        self.running = {}
        self.error = None
        self.starts_per_file = Counter()
        self._lock = threading.Lock()

    def start_activity(self, activity_name, *, args, queue, task_id):
        if self.error is not None:
            raise self.error
        with self._lock:
            if task_id in self.running:
                raise WorkflowAlreadyStartedError(
                    f"task-{task_id}", "TaskRunnerWorkflow"
                )
            self.running[task_id] = (activity_name, args, queue)
            self.starts_per_file.update(args[0].keys())
        return f"task-{task_id}"

    def started_files(self):
        return sorted(
            file_id for _, args, _ in self.running.values() for file_id in args[0]
        )


@pytest.fixture
def temporal():
    fake = FakeTemporal()
    with patch("tfc.temporal.drop_in.start_activity", side_effect=fake.start_activity):
        yield fake


@pytest.fixture
def schedule_now():
    """Schedule ingestion and immediately execute its on_commit callback."""

    def _run(file_metadata, kb_id="kb-1", org_id="org-1"):
        with patch("model_hub.utils.kb_helpers.transaction.on_commit") as on_commit:
            schedule_kb_ingestion_on_commit(file_metadata, kb_id, org_id)
        on_commit.assert_called_once()
        on_commit.call_args[0][0]()

    return _run


def test_concurrent_uploads_start_independent_workflows(temporal, schedule_now):
    schedule_now(FIRST_BATCH)
    schedule_now(SECOND_BATCH)
    schedule_now(THIRD_BATCH)

    assert len(temporal.running) == 3
    assert set(temporal.running) == {
        get_kb_workflow_id("kb-1", FIRST_BATCH),
        get_kb_workflow_id("kb-1", SECOND_BATCH),
        get_kb_workflow_id("kb-1", THIRD_BATCH),
    }
    assert temporal.started_files() == ["file-1", "file-2", "file-3", "file-4"]


def test_duplicate_running_batch_coalesces_without_error(temporal, schedule_now):
    schedule_now(SECOND_BATCH)
    schedule_now(dict(reversed(SECOND_BATCH.items())))

    assert len(temporal.running) == 1
    assert temporal.starts_per_file == Counter({"file-2": 1, "file-3": 1})


def test_retry_after_batch_completes_starts_new_workflow(temporal, schedule_now):
    schedule_now(FIRST_BATCH)
    temporal.running.clear()
    schedule_now(FIRST_BATCH)

    assert len(temporal.running) == 1
    assert temporal.starts_per_file == Counter({"file-1": 2})


def test_non_conflict_temporal_errors_still_propagate(temporal, schedule_now):
    temporal.error = RuntimeError("temporal unavailable")

    with pytest.raises(RuntimeError, match="temporal unavailable"):
        schedule_now(FIRST_BATCH)


def test_caller_metadata_mutation_before_commit_does_not_alter_batch(temporal):
    file_metadata = {"file-1": {"name": "a.txt", "extension": "txt"}}
    with patch("model_hub.utils.kb_helpers.transaction.on_commit") as on_commit:
        schedule_kb_ingestion_on_commit(file_metadata, "kb-1", "org-1")

    file_metadata["file-99"] = {"name": "mutated.txt", "extension": "txt"}
    on_commit.call_args[0][0]()

    assert temporal.started_files() == ["file-1"]


def test_cancel_kb_ingestion_workflow_cancels_legacy_and_batch_workflows():
    cancelled = []

    def _get_handle(workflow_id):
        handle = MagicMock()

        async def _cancel():
            cancelled.append(workflow_id)

        handle.cancel = AsyncMock(side_effect=_cancel)
        return handle

    async def _list_workflows(query):
        assert 'WorkflowId STARTS_WITH "task-kb-ingest-kb-42-"' in query
        for wf_id in (
            "task-kb-ingest-kb-42-batch-a",
            "task-kb-ingest-kb-42-batch-b",
        ):
            yield SimpleNamespace(id=wf_id)

    fake_client = MagicMock()
    fake_client.get_workflow_handle.side_effect = _get_handle
    fake_client.list_workflows.side_effect = _list_workflows

    with (
        patch("model_hub.utils.kb_helpers.KnowledgeBaseFile") as mock_kb_model,
        patch(
            "tfc.temporal.common.client.get_client",
            AsyncMock(return_value=fake_client),
        ),
    ):
        cancel_kb_ingestion_workflow("kb-42")

    mock_kb_model.objects.filter.assert_called_once_with(id="kb-42")
    assert set(cancelled) == {
        "task-kb-ingest-kb-42",
        "task-kb-ingest-kb-42-batch-a",
        "task-kb-ingest-kb-42-batch-b",
    }


def test_cancel_kb_ingestion_workflow_handles_list_workflows_failure():
    cancelled = []

    def _get_handle(workflow_id):
        handle = MagicMock()

        async def _cancel():
            cancelled.append(workflow_id)

        handle.cancel = AsyncMock(side_effect=_cancel)
        return handle

    fake_client = MagicMock()
    fake_client.get_workflow_handle.side_effect = _get_handle
    fake_client.list_workflows.side_effect = RuntimeError("visibility unavailable")

    with (
        patch("model_hub.utils.kb_helpers.KnowledgeBaseFile"),
        patch(
            "tfc.temporal.common.client.get_client",
            AsyncMock(return_value=fake_client),
        ),
    ):
        cancel_kb_ingestion_workflow("kb-42")

    assert cancelled == ["task-kb-ingest-kb-42"]


@pytest.mark.django_db
def test_patch_upload_while_first_file_is_processing_starts_second_workflow(
    auth_client,
    organization,
    workspace,
    user,
    temporal,
    django_capture_on_commit_callbacks,
):
    kb = KnowledgeBaseFile.objects.create(
        organization=organization,
        workspace=workspace,
        name="Concurrent Upload KB",
        status=StatusType.NOT_STARTED.value,
        created_by=user.email,
        size=0,
    )

    with (
        patch.object(
            CreateKnowledgeBaseView,
            "_upload_file_to_s3_background",
            return_value="https://storage.test/kb/file.txt",
        ),
        patch("model_hub.views.develop_dataset.emit_kb_storage_usage"),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            first_resp = auth_client.patch(
                "/model-hub/knowledge-base/",
                {
                    "kb_id": str(kb.id),
                    "file": SimpleUploadedFile(
                        "first.txt", b"first file content", content_type="text/plain"
                    ),
                },
                format="multipart",
            )
        assert first_resp.status_code == status.HTTP_200_OK, first_resp.content
        assert len(temporal.running) == 1

        # First workflow is still running when a second file is added to the same KB.
        with django_capture_on_commit_callbacks(execute=True):
            second_resp = auth_client.patch(
                "/model-hub/knowledge-base/",
                {
                    "kb_id": str(kb.id),
                    "file": SimpleUploadedFile(
                        "second.txt", b"second file content", content_type="text/plain"
                    ),
                },
                format="multipart",
            )
        assert second_resp.status_code == status.HTTP_200_OK, second_resp.content

    kb.refresh_from_db()
    stored_files = list(kb.files.order_by("name"))
    assert [f.name for f in stored_files] == ["first.txt", "second.txt"]
    assert len(temporal.running) == 2
    assert temporal.started_files() == sorted(str(f.id) for f in stored_files)


@pytest.mark.django_db
def test_retry_failed_file_while_sibling_is_processing_starts_workflow(
    auth_client,
    organization,
    workspace,
    user,
    temporal,
    django_capture_on_commit_callbacks,
):
    kb = KnowledgeBaseFile.objects.create(
        organization=organization,
        workspace=workspace,
        name="Concurrent Retry KB",
        status=StatusType.PROCESSING.value,
        created_by=user.email,
        size=100,
    )
    processing_file = Files.objects.create(
        name="in-flight.txt",
        status=StatusType.PROCESSING.value,
        metadata=json.dumps({"size": 50}),
        uploaded_url="https://storage.test/in-flight.txt",
    )
    failed_file = Files.objects.create(
        name="failed.txt",
        status=StatusType.FAILED.value,
        metadata=json.dumps({"size": 50, "error": "temporary failure"}),
        uploaded_url="https://storage.test/failed.txt",
    )
    kb.files.set([processing_file, failed_file])

    # Simulate an active workflow for the in-flight file.
    with django_capture_on_commit_callbacks(execute=True):
        schedule_kb_ingestion_on_commit(
            {str(processing_file.id): {"name": "in-flight.txt", "extension": "txt"}},
            kb.id,
            organization.id,
        )
    assert len(temporal.running) == 1

    with (
        patch(
            "agentic_eval.core.embeddings.serving_client.serving_available",
            return_value=True,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        resp = auth_client.post(
            "/model-hub/knowledge-base/files/retry/",
            {"kb_id": str(kb.id)},
            format="json",
        )

    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert len(temporal.running) == 2
    assert temporal.started_files() == sorted(
        [str(processing_file.id), str(failed_file.id)]
    )


@pytest.mark.django_db
def test_concurrent_file_completions_transition_kb_to_completed(
    organization, workspace, user
):
    kb = KnowledgeBaseFile.objects.create(
        organization=organization,
        workspace=workspace,
        name="Dual Completion KB",
        status=StatusType.PROCESSING.value,
        created_by=user.email,
        size=28,
    )
    file_a = Files.objects.create(
        name="a.txt",
        status=StatusType.PROCESSING.value,
        metadata=json.dumps({"size": 14}),
        uploaded_url="https://storage.test/a.txt",
    )
    file_b = Files.objects.create(
        name="b.txt",
        status=StatusType.PROCESSING.value,
        metadata=json.dumps({"size": 14}),
        uploaded_url="https://storage.test/b.txt",
    )
    kb.files.set([file_a, file_b])

    def _run_file(file_obj):
        indexer = MagicMock()
        indexer.process_s3_file.return_value = {
            "file_id": str(file_obj.id),
            "kb_id": str(kb.id),
        }
        with (
            patch("model_hub.tasks.develop_dataset.KBIndexer", return_value=indexer),
            patch(
                "model_hub.tasks.develop_dataset.is_kb_deleted_or_cancelled",
                return_value=False,
            ),
        ):
            ingest_files_to_s3._original_func(
                {str(file_obj.id): f"knowledge-base/{kb.id}/{file_obj.id}.txt"},
                str(kb.id),
                str(organization.id),
            )

    _run_file(file_a)
    kb.refresh_from_db()
    file_a.refresh_from_db()
    file_b.refresh_from_db()
    assert file_a.status == StatusType.COMPLETED.value
    assert file_b.status == StatusType.PROCESSING.value
    assert kb.status == StatusType.PROCESSING.value

    _run_file(file_b)
    kb.refresh_from_db()
    file_b.refresh_from_db()
    assert file_b.status == StatusType.COMPLETED.value
    assert kb.status == StatusType.COMPLETED.value
    assert kb.last_error is None


@pytest.mark.django_db
def test_partial_failure_preserves_last_error_when_sibling_completes(
    organization, workspace, user
):
    kb = KnowledgeBaseFile.objects.create(
        organization=organization,
        workspace=workspace,
        name="Partial Failure KB",
        status=StatusType.PROCESSING.value,
        created_by=user.email,
        size=28,
    )
    failed_file = Files.objects.create(
        name="bad.txt",
        status=StatusType.PROCESSING.value,
        metadata=json.dumps({"size": 14}),
        uploaded_url="https://storage.test/bad.txt",
    )
    good_file = Files.objects.create(
        name="good.txt",
        status=StatusType.PROCESSING.value,
        metadata=json.dumps({"size": 14}),
        uploaded_url="https://storage.test/good.txt",
    )
    kb.files.set([failed_file, good_file])

    update_kb_status_from_files(
        kb.id,
        failed_file_errors={str(failed_file.id): "Embedding failed"},
        last_error="Embedding failed",
    )
    kb.refresh_from_db()
    assert kb.status == StatusType.PROCESSING.value
    assert kb.last_error == "Embedding failed"

    update_kb_status_from_files(kb.id, completed_file_ids=[str(good_file.id)])
    kb.refresh_from_db()
    assert kb.status == StatusType.PARTIAL_COMPLETED.value
    assert kb.last_error == "Embedding failed"


@pytest.mark.django_db
def test_s3_timeout_on_concurrent_batch_does_not_clobber_completed_sibling(
    organization, workspace, user
):
    kb = KnowledgeBaseFile.objects.create(
        organization=organization,
        workspace=workspace,
        name="Timeout Sibling KB",
        status=StatusType.PROCESSING.value,
        created_by=user.email,
        size=28,
    )
    completed_file = Files.objects.create(
        name="done.txt",
        status=StatusType.COMPLETED.value,
        metadata=json.dumps({"size": 14}),
        uploaded_url="https://storage.test/done.txt",
    )
    timed_out_file = Files.objects.create(
        name="missing.txt",
        status=StatusType.PROCESSING.value,
        metadata=json.dumps({"size": 14}),
        uploaded_url="https://storage.test/missing.txt",
    )
    kb.files.set([completed_file, timed_out_file])

    update_kb_status_from_files(
        kb.id,
        failed_file_ids={str(timed_out_file.id)},
        last_error="All files failed to upload to S3",
    )
    kb.refresh_from_db()
    completed_file.refresh_from_db()
    timed_out_file.refresh_from_db()

    assert completed_file.status == StatusType.COMPLETED.value
    assert timed_out_file.status == StatusType.FAILED.value
    assert kb.status == StatusType.PARTIAL_COMPLETED.value
    assert kb.last_error == "All files failed to upload to S3"
