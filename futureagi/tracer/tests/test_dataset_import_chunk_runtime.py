"""Exercise dataset chunk delivery against real ClickHouse and Postgres."""

import ast
import asyncio
import inspect
import os
import subprocess
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest
from django.db import close_old_connections
from django.utils import timezone
from rest_framework import status
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from model_hub.models.choices import DataTypeChoices, ModelTypes, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.temporal.drop_in.decorator import get_temporal_activities
from tfc.temporal.drop_in.workflow import TaskRunnerWorkflow
from tracer.tasks import dataset as dataset_tasks
from tracer.tasks.dataset import process_spans_chunk_task
from tracer.views import dataset as dataset_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

EMIT = "ee.usage.services.emitter.emit"


@pytest.fixture
def chunk(observation_span, organization, user, workspace):
    dataset = Dataset.no_workspace_objects.create(
        name="Synthetic chunk destination",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type=ModelTypes.GENERATIVE_LLM.value,
    )
    column = Column.no_workspace_objects.create(
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    span = observation_span  # Already seeded in ClickHouse by the fixture.
    args = (
        [span.id],
        str(dataset.id),
        [{"column_id": str(column.id), "span_field": "input"}],
        str(span.project_id),
        str(organization.id),
        None,
    )
    return SimpleNamespace(dataset=dataset, column=column, span=span, args=args)


def _written(chunk):
    return (
        Row.no_workspace_objects.filter(dataset=chunk.dataset).count(),
        Cell.no_workspace_objects.filter(dataset=chunk.dataset).count(),
    )


@pytest.mark.parametrize(
    "identity",
    [
        [str(uuid4())],
        [str(uuid4()), "0"],
        ["not-a-uuid", 0],
        [str(uuid4()), -1],
        "not-a-pair",
        [str(uuid4()), False],
        [23, 0],
    ],
    ids=[
        "short",
        "index-type",
        "invalid-uuid",
        "negative",
        "string",
        "bool",
        "id-type",
    ],
)
def test_invalid_chunk_identity_writes_and_emits_fresh_events(
    chunk, identity, monkeypatch
):
    events = []
    monkeypatch.setattr(EMIT, events.append)

    for _ in range(2):
        assert process_spans_chunk_task.run_sync(*chunk.args, identity) == {
            "rows_created": 1,
            "cells_created": 1,
        }

    assert _written(chunk) == (2, 2)
    first, second = events
    assert first.event_id and second.event_id and first.event_id != second.event_id


@pytest.fixture
def submitted_chunks(monkeypatch):
    """Keep the real drop-in serializer; capture only the outgoing client call."""
    submitted = []

    async def start_workflow(workflow, argument, **kwargs):
        submitted.append(argument)

    async def get_client():
        return SimpleNamespace(start_workflow=start_workflow, namespace="synthetic")

    monkeypatch.setattr("tfc.temporal.common.client.get_client", get_client)
    return submitted


def _submit_chunk(chunk):
    dataset_views.create_new_cells(
        chunk.args[0],
        chunk.dataset,
        [{"column": chunk.column, "span_field": "input"}],
        project_id=chunk.args[3],
        org_id=chunk.args[4],
    )


def _load_base_chunk_activity():
    """Use the pinned BASE implementation without altering the worker registry."""
    try:
        source = subprocess.run(
            [
                "git",
                "show",
                "f564632324d276d34d8096f5446ba4bf58389cea:futureagi/tracer/tasks/dataset.py",
            ],
            cwd=Path(__file__).resolve().parents[3],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return None
    if source.returncode != 0:  # A shallow checkout may not contain BASE.
        return None

    path = "base_tracer_tasks_dataset.py"
    tree = ast.parse(source.stdout, filename=path)
    definition = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "process_spans_chunk_task"
    )
    # Remove registration only, not the legacy signature or activity body.
    definition.decorator_list.clear()
    module = ModuleType("base_tracer_tasks_dataset")
    exec(compile(tree, path, "exec"), module.__dict__)
    return module.process_spans_chunk_task


def test_head_producer_payload_runs_on_the_legacy_chunk_worker(
    chunk, submitted_chunks, monkeypatch
):
    events = []
    monkeypatch.setattr(EMIT, events.append)
    _submit_chunk(chunk)
    (payload,) = submitted_chunks
    assert payload.activity_name == "process_spans_chunk_task"
    assert payload.args[5] is None

    base_activity = _load_base_chunk_activity()
    if base_activity is None:
        # Keep checking the legacy wire shape even without the historical source.
        assert len(payload.args) == 6 and payload.kwargs == {}
        return

    bound = inspect.signature(base_activity).bind(*payload.args, **payload.kwargs)
    assert base_activity(*bound.args, **bound.kwargs) == {
        "rows_created": 1,
        "cells_created": 1,
    }
    assert _written(chunk) == (1, 1)
    assert len(events) == 1
    assert events[0].event_id


def test_rejected_publish_is_recovered_on_chunk_redelivery(chunk, monkeypatch):
    attempted = []
    accepted = []

    def emit(event):
        attempted.append(event)
        if len(attempted) == 1:
            raise TimeoutError("synthetic publisher unavailable")
        accepted.append(event)

    monkeypatch.setattr(EMIT, emit)
    args = (*chunk.args, (str(uuid4()), 0))
    assert process_spans_chunk_task.run_sync(*args) == {
        "rows_created": 1,
        "cells_created": 1,
    }
    assert _written(chunk) == (1, 1)
    assert len(attempted) == 1 and not accepted

    assert process_spans_chunk_task.run_sync(*args) == {
        "rows_created": 1,
        "cells_created": 1,
    }
    assert len(accepted) == 1
    assert _written(chunk) == (1, 1)
    from tracer.models.dataset_import import DatasetImportChunkReceipt

    receipt = DatasetImportChunkReceipt.objects.get(dataset=chunk.dataset)
    assert receipt.published_at is not None
    assert receipt.rows_created == receipt.cells_created == 1
    assert len({str(receipt.event_id), *(str(e.event_id) for e in attempted)}) == 1
    assert receipt.data_size == accepted[0].amount


def test_stale_pending_chunk_receipt_is_drained_once(chunk, monkeypatch):
    attempted = []
    accepted = []
    unavailable = True

    def emit(event):
        attempted.append(event)
        if unavailable:
            raise TimeoutError("synthetic publisher unavailable")
        accepted.append(event)

    monkeypatch.setattr(EMIT, emit)
    args = (*chunk.args, (str(uuid4()), 0))
    assert process_spans_chunk_task.run_sync(*args) == {
        "rows_created": 1,
        "cells_created": 1,
    }
    assert _written(chunk) == (1, 1)
    assert len(attempted) == 1 and not accepted

    drain = dataset_tasks.publish_pending_import_chunk_receipts
    assert drain(limit=10) == 0
    assert len(attempted) == 1  # The receipt is still fresh.
    from tracer.models.dataset_import import DatasetImportChunkReceipt

    receipts = DatasetImportChunkReceipt.objects.filter(dataset=chunk.dataset)
    receipt = receipts.get()
    assert receipt.published_at is None
    receipts.update(created_at=timezone.now() - timedelta(minutes=10))
    assert drain(limit=10) == 0  # A failed drain must leave the intent pending.
    assert len(attempted) == 2 and not accepted
    receipt.refresh_from_db()
    assert receipt.published_at is None

    unavailable = False
    assert drain(limit=10) == 1
    assert drain(limit=10) == 0
    assert len(attempted) == 3 and len(accepted) == 1
    receipt.refresh_from_db()
    assert receipt.published_at is not None
    assert len({str(receipt.event_id), *(str(e.event_id) for e in attempted)}) == 1
    assert _written(chunk) == (1, 1)


def test_temporal_retries_a_chunk_after_its_rows_and_event_commit(
    chunk, submitted_chunks, monkeypatch
):
    events = []
    close_attempts = []
    injected_after_commit = []
    monkeypatch.setattr(EMIT, events.append)

    def interrupt_after_first_commit():
        # This hook is patched only inside the activity body, not in the
        # worker's connection wrapper or in the writer's transaction.
        close_old_connections()
        attempt = activity.info().attempt
        close_attempts.append(attempt)
        if close_attempts == [1, 1]:
            assert len(events) == 1
            injected_after_commit.append(attempt)
            raise RuntimeError("synthetic interruption after the first commit")

    monkeypatch.setattr(
        dataset_tasks, "close_old_connections", interrupt_after_first_commit
    )
    _submit_chunk(chunk)
    (payload,) = submitted_chunks
    queue = f"dataset-chunk-test-{uuid4()}"
    runner_input = replace(payload, queue=queue, max_retries=2, time_limit=30)
    activity_fn = next(
        fn
        for fn in get_temporal_activities(queue="tasks_l")
        if activity._Definition.must_from_callable(fn).name == payload.activity_name
    )

    async def run():
        options = {}
        if path := os.environ.get("TEMPORAL_TEST_SERVER"):
            options["test_server_existing_path"] = path
        async with await WorkflowEnvironment.start_time_skipping(**options) as env:
            async with Worker(
                env.client,
                task_queue=queue,
                workflows=[TaskRunnerWorkflow],
                activities=[activity_fn],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                async with asyncio.timeout(60):
                    return await env.client.execute_workflow(
                        TaskRunnerWorkflow.run,
                        runner_input,
                        id=queue,
                        task_queue=queue,
                    )

    output = asyncio.run(run())
    assert output.status == "completed"
    assert output.result["result"] == {"rows_created": 1, "cells_created": 1}
    assert injected_after_commit == [1]
    assert close_attempts == [1, 1, 2, 2]
    assert _written(chunk) == (1, 1)
    from tracer.models.dataset_import import DatasetImportChunkReceipt

    receipt = DatasetImportChunkReceipt.objects.get(dataset=chunk.dataset)
    assert receipt.published_at is not None
    assert {str(event.event_id) for event in events} == {str(receipt.event_id)}
    assert len(events) == 1  # The acknowledged first publish needs no resend.


@pytest.mark.parametrize("recovery", ["redelivery-then-drain", "drain-only"])
def test_pending_chunk_can_publish_after_destination_is_soft_deleted(
    chunk, auth_client, monkeypatch, recovery
):
    from tracer.models.dataset_import import DatasetImportChunkReceipt

    attempts = []
    accepted = []
    unavailable = True
    result = {"rows_created": 1, "cells_created": 1}

    def emit(event):
        attempts.append(event)
        if unavailable:
            raise TimeoutError("synthetic publisher unavailable before acceptance")
        accepted.append(event)

    monkeypatch.setattr(EMIT, emit)
    operation_id = uuid4()
    args = (*chunk.args, [str(operation_id), 0])
    assert process_spans_chunk_task.run_sync(*args) == result
    assert _written(chunk) == (1, 1)
    assert len(attempts) == 1 and not accepted
    receipts = DatasetImportChunkReceipt.objects.filter(operation_id=operation_id)
    assert receipts.get().published_at is None

    response = auth_client.delete(
        "/model-hub/develops/delete_dataset/",
        {"dataset_ids": [str(chunk.dataset.pk)]},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    chunk.dataset.refresh_from_db()
    assert chunk.dataset.deleted

    unavailable = False
    if recovery == "redelivery-then-drain":
        assert process_spans_chunk_task.run_sync(*args) == result
    receipts.update(created_at=timezone.now() - timedelta(minutes=10))
    dataset_tasks.publish_pending_import_chunk_receipts(limit=10)

    assert len(accepted) == 1, f"only {len(attempts)} publisher attempt(s)"
    receipt = receipts.get()
    assert receipt.published_at is not None
    assert (
        str(accepted[0].event_id) == str(receipt.event_id) == str(attempts[0].event_id)
    )
    assert accepted[0].org_id == str(chunk.dataset.organization_id)
