"""Recover a span import through the same Observe HTTP endpoint that accepted it."""

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4, uuid5

import pytest
from django.db import connection
from django.utils import timezone

from conftest import _ch_test_apply_v2_schema, _ch_test_owned_database
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tracer.models.observation_span import ObservationSpan
from tracer.tasks.dataset import DATASET_IMPORT_CHUNK_KEY, process_spans_chunk_task
from tracer.tests._ch_seed import seed_ch_spans
from tracer.views import dataset as dataset_views

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db(transaction=True)]

NEW = "/tracer/dataset/add_to_new_dataset/"
EXISTING = "/tracer/dataset/add_to_existing_dataset/"
MAPPING = [{"col_name": "input", "span_field": "input", "data_type": "text"}]
CHUNK_NAMESPACE = UUID("14b691f7-b00d-42df-a7ce-1eeecf863fe8")
SECOND_INPUT = "synthetic-reject-second-chunk"


def _event_id(chunk):
    operation_id, chunk_index = chunk
    return str(uuid5(CHUNK_NAMESPACE, f"{operation_id}:{chunk_index}"))


def _post(client, route, body, key=None):
    headers = {} if key is None else {"HTTP_IDEMPOTENCY_KEY": key}
    return client.post(route, body, format="json", **headers)


@pytest.fixture(scope="module")
def replay_database():
    # Other dataset files truncate the default ClickHouse spans table.
    with _ch_test_owned_database("test_t09r_replay_") as database:
        _ch_test_apply_v2_schema(database)
        yield database


@pytest.fixture
def seed_spans(observe_project, session_trace, replay_database, settings):
    settings.CLICKHOUSE_V2 = {
        **getattr(settings, "CLICKHOUSE_V2", {}),
        "CH25_DATABASE": replay_database,
    }

    def seed(*inputs):
        now = timezone.now()
        spans = [
            ObservationSpan.no_workspace_objects.create(
                id=f"replay_{uuid4().hex[:16]}",
                project=observe_project,
                trace=session_trace,
                name="synthetic span",
                observation_type="llm",
                start_time=now,
                end_time=now,
                input={"prompt": text},
                output={"completion": "example answer"},
                model="stub-model",
                status="OK",
            )
            for text in inputs
        ]
        seed_ch_spans(spans)
        return [str(span.id) for span in spans]

    return seed


@pytest.fixture
def target(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Synthetic replay target", organization=organization, workspace=workspace, user=user
    )
    Column.no_workspace_objects.create(
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    return dataset


@pytest.fixture
def deliveries(monkeypatch):
    monkeypatch.setattr(dataset_views, "CHUNK_SIZE", 1)
    state = SimpleNamespace(chunks=[], events=[], commits=[])

    def unavailable_queue(batch, dataset_id, columns, project_id, org_id, context):
        # The producer carries the chunk identity in the first column mapping.
        identity = columns[0].get(DATASET_IMPORT_CHUNK_KEY) if columns else None
        state.chunks.append((batch, dataset_id, tuple(identity) if identity else None))
        state.commits.append(connection.get_autocommit())
        raise TimeoutError("submit acknowledgement was lost")

    def collect_event(event):
        if event.event_type == "dataset_row_from_spans":
            state.events.append(str(event.event_id))

    monkeypatch.setattr(process_spans_chunk_task, "delay", unavailable_queue)
    monkeypatch.setattr("ee.usage.services.emitter.emit", collect_event)
    return state


@contextmanager
def _reject_second_input(dataset_id):
    """Fail a real cell write so only that chunk's row transaction rolls back."""
    table = connection.ops.quote_name(Cell._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            CREATE FUNCTION test_reject_import_cell() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.dataset_id::text = TG_ARGV[0] AND position(TG_ARGV[1] in NEW.value) > 0 THEN
                    RAISE EXCEPTION 'synthetic cell write failure';
                END IF;
                RETURN NEW;
            END
            $$
            """
        )
        cursor.execute(
            f"""CREATE TRIGGER test_reject_import_cell BEFORE INSERT ON {table}
                FOR EACH ROW EXECUTE FUNCTION test_reject_import_cell(%s, %s)""",
            [str(dataset_id), SECOND_INPUT],
        )
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TRIGGER test_reject_import_cell ON {table}")
            cursor.execute("DROP FUNCTION test_reject_import_cell()")


def _append_body(target, project, span_ids):
    return {
        "dataset_id": str(target.pk),
        "project": str(project.pk),
        "span_ids": span_ids,
        "mapping_config": MAPPING,
    }


def test_append_recovers_after_a_committed_chunk_and_failed_response(
    auth_client, observe_project, target, seed_spans, deliveries
):
    span_ids = seed_spans("synthetic first chunk", SECOND_INPUT)
    body = _append_body(target, observe_project, span_ids)
    key = str(uuid4())

    with _reject_second_input(target.pk):
        first = _post(auth_client, EXISTING, body, key)
    assert first.status_code == 500, first.data
    assert Row.no_workspace_objects.filter(dataset=target).count() == 1
    first_chunks = deliveries.chunks.copy()
    first_identity, failed_identity = [chunk[2] for chunk in first_chunks]
    assert first_identity[1] == 0 and failed_identity == (first_identity[0], 1)
    assert deliveries.events == [_event_id(first_identity)]

    second = _post(auth_client, EXISTING, body, key)
    assert second.status_code == 200, second.data
    assert deliveries.commits == [True] * 4
    assert deliveries.chunks[2:] == first_chunks
    replay_events = deliveries.events[1:]
    # Before chunk receipts the replay may publish chunk 0 again. It must do so
    # under its original ID; if a receipt skips it, chunk 1 still has to publish.
    assert replay_events in (
        [_event_id(first_identity), _event_id(failed_identity)],
        [_event_id(failed_identity)],
    )


@pytest.mark.parametrize("keyed", [True, False], ids=["different-keys", "no-key"])
def test_independent_appends_emit_fresh_ids(
    auth_client, observe_project, target, seed_spans, deliveries, keyed
):
    body = _append_body(target, observe_project, seed_spans("first", "second"))
    first = _post(auth_client, EXISTING, body, str(uuid4()) if keyed else None)
    second = _post(auth_client, EXISTING, body, str(uuid4()) if keyed else None)
    assert first.status_code == 200, first.data
    assert second.status_code == 200, second.data
    assert len(deliveries.events) == len(set(deliveries.events)) == 4


def test_same_key_with_a_different_body_does_not_dispatch(
    auth_client, observe_project, target, seed_spans, deliveries
):
    first_span, other_span = seed_spans("first", "second")
    body = _append_body(target, observe_project, [first_span])
    key = str(uuid4())
    first = _post(auth_client, EXISTING, body, key)
    assert first.status_code == 200, first.data

    conflict = _post(auth_client, EXISTING, {**body, "span_ids": [other_span]}, key)
    assert conflict.status_code == 422, conflict.data
    assert conflict.data["detail"] == "Idempotency-Key was already used for a different request"
    assert len(deliveries.chunks) == len(deliveries.events) == 1


def test_new_dataset_replay_reuses_the_target_and_chunk_ids(auth_client, seed_spans, deliveries):
    body = {
        "span_ids": seed_spans("first", "second"),
        "new_dataset_name": "Synthetic replay create",
        "mapping_config": MAPPING,
    }
    key = str(uuid4())
    first = _post(auth_client, NEW, body, key)
    second = _post(auth_client, NEW, body, key)
    assert first.status_code == 200, first.data
    assert second.status_code == 200, second.data
    dataset_id = first.data["result"]["dataset_id"]
    assert second.data["result"]["dataset_id"] == dataset_id
    assert Dataset.no_workspace_objects.filter(name=body["new_dataset_name"]).count() == 1
    assert deliveries.commits == [True] * 4
    assert deliveries.chunks[:2] == deliveries.chunks[2:]
    original_ids = [_event_id(chunk[2]) for chunk in deliveries.chunks[:2]]
    assert deliveries.events in (original_ids, original_ids * 2)


def test_selection_and_chunk_boundaries_are_frozen_at_admission(
    auth_client, observe_project, target, seed_spans, deliveries, monkeypatch
):
    initial = seed_spans("first", "second")
    body = {**_append_body(target, observe_project, []), "select_all": True}
    key = str(uuid4())
    first = _post(auth_client, EXISTING, body, key)
    assert first.status_code == 200, first.data
    first_chunks = deliveries.chunks.copy()
    assert {batch[0] for batch, _, _ in first_chunks} == set(initial)
    assert len(first_chunks) == 2

    seed_spans("arrived after admission")
    monkeypatch.setattr(dataset_views, "CHUNK_SIZE", 2)
    replay = _post(auth_client, EXISTING, body, key)
    assert replay.status_code == 200, replay.data
    assert deliveries.chunks[2:] == first_chunks


@pytest.mark.parametrize(
    "key", ["", "not-a-uuid", "f23e0dbae6734f769ff53734a148a778", "F23E0DBA-E673-4F76-9FF5-3734A148A778"],
    ids=["empty", "invalid", "compact", "uppercase"],
)
def test_noncanonical_key_is_rejected_before_dispatch(
    auth_client, observe_project, target, seed_spans, deliveries, key
):
    body = _append_body(target, observe_project, seed_spans("first"))
    response = _post(auth_client, EXISTING, body, key)
    assert response.status_code == 400, response.data
    assert "canonical UUID" in response.data["detail"]
    assert not deliveries.chunks and not deliveries.events
