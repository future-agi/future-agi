"""Exercise receipt recovery without redelivering a dataset import chunk."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from django.db import connections
from django.utils import timezone
from temporalio import activity
from temporalio.testing import ActivityEnvironment

from model_hub.models.choices import ModelTypes
from model_hub.models.develop_dataset import Dataset
from tfc.temporal.common import registry
from tfc.temporal.drop_in.workflow import TaskRunnerWorkflow
from tfc.temporal.schedules.manager import _build_schedule_for_config
from tfc.temporal.schedules.tracer import TRACER_SCHEDULES
from tracer.models.dataset_import import DatasetImportChunkReceipt
from tracer.tasks.dataset import publish_pending_import_chunk_receipts

pytestmark = pytest.mark.django_db(transaction=True)

EMIT = "ee.usage.services.emitter.emit"


@pytest.fixture
def owed_receipt(organization, user, workspace):
    dataset = Dataset.no_workspace_objects.create(
        name="Synthetic receipt destination",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type=ModelTypes.GENERATIVE_LLM.value,
    )
    receipt = DatasetImportChunkReceipt.objects.create(
        operation_id=uuid4(),
        chunk_index=0,
        dataset=dataset,
        event_id=uuid4(),
        rows_created=1,
        cells_created=1,
        data_size=32,
    )
    DatasetImportChunkReceipt.objects.filter(pk=receipt.pk).update(
        created_at=timezone.now() - timedelta(minutes=10)
    )
    return receipt


def test_scheduled_drain_recovers_owed_receipt_without_redelivery(
    owed_receipt, monkeypatch
):
    config = next(
        (
            entry
            for entry in TRACER_SCHEDULES
            if entry.schedule_id == "drain-pending-import-chunk-receipts"
        ),
        None,
    )
    assert config is not None, "No Temporal schedule drains pending import chunk receipts"
    assert config.activity_name == "drain_pending_import_chunk_receipts"
    assert config.queue == "tasks_s"
    assert config.interval_seconds == 60
    activities = {
        activity._Definition.must_from_callable(fn).name: fn
        for fn in registry.get_activities_for_queue(config.queue)
    }
    assert config.activity_name in activities
    schedule = _build_schedule_for_config(config)
    env = ActivityEnvironment()
    events = []
    monkeypatch.setattr(EMIT, events.append)

    async def execute(name, payload, **options):
        return await env.run(activities[name], payload)

    monkeypatch.setattr(
        "tfc.temporal.drop_in.workflow.workflow.execute_activity", execute
    )

    first = asyncio.run(TaskRunnerWorkflow().run(schedule.action.args[0]))
    assert first.status == "completed"
    assert first.result == {"result": 1, "status": "completed"}
    owed_receipt.refresh_from_db()
    published_at = owed_receipt.published_at
    assert published_at is not None

    second = asyncio.run(TaskRunnerWorkflow().run(schedule.action.args[0]))
    assert second.status == "completed"
    assert second.result == {"result": 0, "status": "completed"}
    owed_receipt.refresh_from_db()
    assert owed_receipt.published_at == published_at
    assert DatasetImportChunkReceipt.objects.get(dataset_id=owed_receipt.dataset_id).pk == (
        owed_receipt.pk
    )
    assert [str(event.event_id) for event in events] == [str(owed_receipt.event_id)]


def test_concurrent_drains_publish_owed_receipt_once(owed_receipt, monkeypatch):
    first_publishing = Event()
    release_first = Event()
    events = []

    def emit(event):
        events.append(str(event.event_id))
        if not first_publishing.is_set():
            first_publishing.set()
            if not release_first.wait(timeout=15):
                raise TimeoutError("synthetic first drain was not released")

    monkeypatch.setattr(EMIT, emit)

    def drain():
        try:
            return publish_pending_import_chunk_receipts(limit=1)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(drain)
        try:
            # Run the second drain on its own connection while the first is
            # inside the publisher, before the receipt can be marked published.
            assert first_publishing.wait(timeout=10)
            second_count = executor.submit(drain).result(timeout=10)
        finally:
            release_first.set()
        first_count = first.result(timeout=10)

    receipt = DatasetImportChunkReceipt.objects.get(dataset_id=owed_receipt.dataset_id)
    assert receipt.pk == owed_receipt.pk
    assert receipt.published_at is not None
    assert events == [str(owed_receipt.event_id)]
    assert (first_count, second_count) == (1, 0)
