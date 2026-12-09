"""A replay of a committed span import chunk keeps its usage event identity."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ee.usage.schemas.events import UsageEvent
from tracer.models.dataset_import import DatasetImportChunkReceipt
from tracer.tasks.dataset import process_spans_chunk_task
from tracer.tests.test_dataset_import_chunk_runtime import EMIT
from tracer.tests.test_dataset_import_chunk_runtime import chunk as chunk
from tracer.views import dataset as dataset_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize("replay", ["activity-retry", "sync-fallback"])
def test_import_chunk_replay_reuses_one_usage_event_id(chunk, monkeypatch, replay):
    monkeypatch.setattr(dataset_views, "CHUNK_SIZE", 1)
    events = []
    queued = []

    def emit(event):
        events.append(event)
        if len(events) == 1:
            # The event made it out, but the publisher did not acknowledge it.
            # A redelivery must resend this pending receipt with the same ID.
            raise TimeoutError("publish acknowledgement was lost")

    async def start_workflow(workflow, argument, **kwargs):
        queued.append(argument.args)
        if replay == "sync-fallback" and len(queued) == 1:
            raise TimeoutError("submit acknowledgement was lost")

    async def get_client():
        return SimpleNamespace(start_workflow=start_workflow, namespace="synthetic")

    monkeypatch.setattr(EMIT, emit)
    monkeypatch.setattr("tfc.temporal.common.client.get_client", get_client)

    def submit():
        dataset_views.create_new_cells(
            # Identical span inputs in different chunks still occupy different steps.
            [chunk.span.id, chunk.span.id],
            chunk.dataset,
            [{"column": chunk.column, "span_field": "input"}],
            project_id=chunk.args[3],
            org_id=chunk.args[4],
        )

    submit()
    first, second = queued
    if replay == "activity-retry":
        process_spans_chunk_task.run_sync(*first)
    # The first attempt (activity or synchronous fallback) already emitted.
    assert len(events) == 1
    process_spans_chunk_task.run_sync(*first)
    process_spans_chunk_task.run_sync(*second)

    # An independently accepted import repeats the same content into the same dataset.
    submit()
    for args in queued[2:]:
        process_spans_chunk_task.run_sync(*args)

    event_ids = [getattr(event, "event_id", None) for event in events]
    initial_id, replay_id, second_id, new_first_id, new_second_id = event_ids
    assert initial_id == replay_id
    assert all(event_ids)
    assert len({initial_id, second_id, new_first_id, new_second_id}) == 4


def test_legacy_import_chunk_emits_fresh_usage_events(chunk, monkeypatch):
    events = []
    event_factory = Mock(wraps=UsageEvent)
    monkeypatch.setattr("ee.usage.schemas.events.UsageEvent", event_factory)
    monkeypatch.setattr(EMIT, events.append)
    process_spans_chunk_task.run_sync(*chunk.args)
    process_spans_chunk_task.run_sync(*chunk.args)

    assert len(events) == 2
    assert event_factory.call_count == 2
    assert all(
        "event_id" not in call.kwargs for call in event_factory.call_args_list
    )
    assert not DatasetImportChunkReceipt.objects.filter(dataset=chunk.dataset).exists()
