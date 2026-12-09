import base64
import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO
from uuid import uuid4

import pytest
from django.apps import apps
from django.db import IntegrityError, connection
from minio import Minio
from PIL import Image

from model_hub.models.choices import CellStatus, DataTypeChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views.datasets.create.file_upload import process_media_batch
from model_hub.views.utils import hugginface
from tfc.temporal.background_tasks.activities import process_huggingface_dataset_activity
from tfc.utils import storage, storage_client

pytestmark = [
    pytest.mark.requires_ee,
    # Run with real commits without flushing every application on the shared server.
    pytest.mark.django_db(transaction=True, available_apps=["model_hub"]),
]


def _image(color):
    buffer = BytesIO()
    Image.new("RGB", (1, 1), color).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


@pytest.fixture
def image_objects(monkeypatch):
    # Use a private bucket in the test compose, not the deployment's uploads.
    endpoint = os.environ.get("MINIO_ENDPOINT")
    access = os.environ.get("MINIO_ACCESS_KEY")
    secret = os.environ.get("MINIO_SECRET_KEY")
    if not (endpoint and access and secret):
        pytest.skip("Requires the MinIO test compose")
    endpoint = f"http://{endpoint}" if "://" not in endpoint else endpoint
    bucket = f"test-image-redrive-{uuid4().hex}"
    monkeypatch.setenv("S3_ENDPOINT", endpoint)
    monkeypatch.setenv("S3_ENDPOINT_URL", endpoint)
    monkeypatch.setenv("MINIO_URL", endpoint)
    monkeypatch.delenv("S3_SECURE", raising=False)
    monkeypatch.setenv("S3_ACCESS_KEY", access)
    monkeypatch.setenv("S3_SECRET_KEY", secret)
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "_client", None)
    monkeypatch.setattr(storage, "UPLOAD_BUCKET_NAME", bucket)
    client = storage.get_storage_client()

    def objects(dataset):
        return {
            obj.object_name: obj.etag
            for obj in client.list_objects(
                bucket, prefix=f"images/{dataset.id}/", recursive=True
            )
        }

    yield objects

    if client.bucket_exists(bucket):
        for obj in client.list_objects(bucket, recursive=True):
            client.remove_object(bucket, obj.object_name)
        client.remove_bucket(bucket)


@pytest.fixture
def image_events(monkeypatch):
    events = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
    return events


@pytest.fixture
def import_slot(organization, workspace):
    def allocate(data_type):
        dataset = Dataset.objects.create(
            name="Synthetic image import", organization=organization, workspace=workspace
        )
        column = Column.objects.create(
            dataset=dataset,
            name="image",
            data_type=data_type,
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
        )
        row = Row.objects.create(dataset=dataset, order=0)
        return dataset, row, column

    return allocate


@contextmanager
def _reject_status(instance, status, name):
    # The database rejects completion after external side effects; neither
    # the activity nor the receipt write is mocked. Scope to this fixture row.
    table = connection.ops.quote_name(instance._meta.db_table)
    constraint = connection.ops.quote_name(name)
    with connection.cursor() as cursor:
        cursor.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {constraint} "
            "CHECK (id != %s OR status != %s)",
            [instance.pk, status],
        )
    try:
        with pytest.raises(IntegrityError, match=name):
            yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"ALTER TABLE {table} DROP CONSTRAINT {constraint}")


def test_huggingface_redrive_keeps_the_committed_image_after_the_split_changes(
    monkeypatch, import_slot, image_objects, image_events
):
    dataset, row, column = import_slot(DataTypeChoices.IMAGE.value)
    # An unpinned provider serves different bytes on the retry.
    sources = iter([_image("red"), _image("blue"), _image("blue")])
    loaded = []

    def load_split(*args, **kwargs):
        assert "revision" not in kwargs
        loaded.append(next(sources))
        return [{"image": loaded[-1]}]

    monkeypatch.setattr(hugginface, "load_hf_dataset_with_retries", load_split)

    def run(slot):
        dataset, row, column = slot
        process_huggingface_dataset_activity.run_sync(
            str(dataset.id),
            "synthetic/images",
            "default",
            "train",
            str(dataset.organization_id),
            1,
            [str(column.id)],
            {"0": str(row.id)},
        )

    slot = dataset, row, column
    cells = Cell.objects.filter(dataset=dataset, row=row, column=column)
    with _reject_status(column, StatusType.COMPLETED.value, "stop_image_import_completion"):
        run(slot)

    committed = cells.get(status=CellStatus.PASS.value)
    objects = image_objects(dataset)
    assert len(objects) == len(image_events) == 1
    event_id = image_events[0].event_id

    run(slot)
    assert len(loaded) == 2 and loaded[0] != loaded[1]
    assert (
        cells.count(),
        len(image_objects(dataset)),
        len({event.event_id for event in image_events}),
    ) == (1, 1, 1)
    assert cells.values_list("id", "value", "status").get() == (
        committed.id,
        committed.value,
        CellStatus.PASS.value,
    )
    assert image_objects(dataset) == objects
    assert [event.event_id for event in image_events] == [event_id]

    new_slot = import_slot(DataTypeChoices.IMAGE.value)
    new_dataset, new_row, new_column = new_slot
    run(new_slot)
    assert Cell.objects.filter(
        dataset=new_dataset, row=new_row, column=new_column, status=CellStatus.PASS.value
    ).count() == len(image_objects(new_dataset)) == 1
    assert len(image_events) == 2
    assert image_events[-1].event_id != event_id


def test_images_restage_gets_new_slot_events_but_same_revision_reuses_them(
    import_slot, image_objects, image_events
):
    dataset, row, column = import_slot(DataTypeChoices.IMAGES.value)
    cell = Cell.objects.create(
        dataset=dataset,
        row=row,
        column=column,
        status=CellStatus.RUNNING.value,
        value_infos="{}",
    )

    def run():
        process_media_batch.run_sync(str(dataset.id), [str(cell.id)])

    def event_ids(start):
        return [event.event_id for event in image_events[start:]]

    red = _image("red")
    revisions = []
    first_slot_ids = []
    for source in (red, _image("blue"), red):
        staged = json.dumps([source, red])
        cell.value = staged
        cell.status = CellStatus.RUNNING.value
        cell.save(update_fields=("value", "status", "updated_at"))
        revisions.append(cell.updated_at)

        # Both slots upload; the database then rejects the cell receipt.
        start = len(image_events)
        with _reject_status(cell, CellStatus.PASS.value, "stop_multi_image_receipt"):
            run()
        first = event_ids(start)
        assert len(first) == len(set(first)) == 2
        first_slot_ids.append(first[0])
        cell.refresh_from_db()
        assert (cell.status, cell.value, cell.updated_at) == (
            CellStatus.RUNNING.value,
            staged,
            revisions[-1],
        )

        start = len(image_events)
        run()
        assert event_ids(start) == first
        cell.refresh_from_db()
        assert cell.status == CellStatus.PASS.value
        assert cell.updated_at == revisions[-1]
        assert len(json.loads(cell.value)) == 2

        # Redriving a saved receipt must not touch the objects or emit again.
        saved_objects = image_objects(dataset)
        start = len(image_events)
        run()
        assert event_ids(start) == []
        assert image_objects(dataset) == saved_objects

    assert len(set(revisions)) == 3
    assert len(set(first_slot_ids)) == 3, first_slot_ids
    assert len(set(event_ids(0))) == 6


def _import(slot):
    dataset, row, column = slot
    process_huggingface_dataset_activity.run_sync(
        str(dataset.id),
        "synthetic/images",
        "default",
        "train",
        str(dataset.organization_id),
        1,
        [str(column.id)],
        {"0": str(row.id)},
    )


class _Attempt(threading.Thread):
    """One import attempt on its own thread and database connection."""

    def __init__(self, slot):
        super().__init__(daemon=True)
        self.slot = slot
        self.error = None

    def run(self):
        try:
            _import(self.slot)
        except BaseException as e:  # noqa: BLE001 - reported by finish()
            self.error = e
        finally:
            connection.close()

    def finish(self, timeout=60):
        self.join(timeout)
        assert not self.is_alive(), "import attempt did not finish"
        return self.error


def _slot_state(slot, image_objects, image_events):
    dataset, row, column = slot
    return (
        Cell.objects.filter(dataset=dataset, row=row, column=column).count(),
        len(image_objects(dataset)),
        len(image_events),
        len({event.event_id for event in image_events}),
    )


def _slot_claim(slot):
    # The claim row is the slot's receipt; absent before the claim existed.
    model = apps.all_models["model_hub"].get("importimageslotclaim")
    if model is None:
        return None
    dataset, row, column = slot
    return model.objects.filter(
        dataset_id=dataset.id, row_id=row.id, column_id=column.id
    ).first()


@pytest.fixture
def one_split_image(monkeypatch):
    image = _image("red")
    monkeypatch.setattr(
        hugginface, "load_hf_dataset_with_retries", lambda *_, **__: [{"image": image}]
    )


def test_huggingface_redelivery_during_the_first_put_reuses_its_slot(
    monkeypatch, import_slot, image_objects, image_events, one_split_image
):
    # The second attempt runs while the first is still storing its object.
    slot = import_slot(DataTypeChoices.IMAGE.value)
    put_object = Minio.put_object
    first_put = threading.Event()
    second_done = threading.Event()
    calls = []

    def put(self, *args, **kwargs):
        calls.append(kwargs.get("object_name"))
        if len(calls) == 1:
            first_put.set()
            second_done.wait(timeout=5)
        return put_object(self, *args, **kwargs)

    monkeypatch.setattr(Minio, "put_object", put)
    first = _Attempt(slot)
    first.start()
    assert first_put.wait(timeout=30)
    second = _Attempt(slot)
    second.start()
    second_error = second.finish()
    second_done.set()
    assert (first.finish(), second_error) == (None, None)

    assert _slot_state(slot, image_objects, image_events) == (1, 1, 1, 1)
    dataset, row, column = slot
    cell = Cell.objects.get(dataset=dataset, row=row, column=column)
    assert cell.status == CellStatus.PASS.value
    assert [name for name in image_objects(dataset) if cell.value.endswith(name)]


def test_overlapping_first_huggingface_attempts_store_one_image_and_cell(
    monkeypatch, import_slot, image_objects, image_events, one_split_image
):
    # Two first attempts pass the committed-cell check together. Neither is
    # serialised by the test: each waits for the other at its put, and goes
    # on alone once the wait times out.
    slot = import_slot(DataTypeChoices.IMAGE.value)
    put_object = Minio.put_object
    both_putting = threading.Barrier(2)

    def put(self, *args, **kwargs):
        try:
            both_putting.wait(timeout=5)
        except threading.BrokenBarrierError:
            pass
        return put_object(self, *args, **kwargs)

    monkeypatch.setattr(Minio, "put_object", put)
    attempts = [_Attempt(slot), _Attempt(slot)]
    for attempt in attempts:
        attempt.start()
    assert [attempt.finish() for attempt in attempts] == [None, None]

    assert _slot_state(slot, image_objects, image_events) == (1, 1, 1, 1)
    dataset, row, column = slot
    cell = Cell.objects.get(dataset=dataset, row=row, column=column)
    assert cell.status == CellStatus.PASS.value
    assert [name for name in image_objects(dataset) if cell.value.endswith(name)]


def test_stalled_slot_holder_writes_nothing_after_another_attempt_takes_over(
    monkeypatch, import_slot, image_objects, image_events, one_split_image
):
    # Attempt 1 claims the slot and stalls before its put, past the lease.
    # Attempt 2 takes the slot over and commits. Attempt 1 then resumes.
    monkeypatch.setattr(
        hugginface, "_IMAGE_SLOT_LEASE", timedelta(seconds=1), raising=False
    )
    slot = import_slot(DataTypeChoices.IMAGE.value)
    open_image = storage.Image.open
    stalled = threading.Event()
    resume = threading.Event()
    opened = []

    def open_and_stall_once(*args, **kwargs):
        opened.append(threading.get_ident())
        if len(opened) == 1:
            stalled.set()
            resume.wait(timeout=30)
        return open_image(*args, **kwargs)

    monkeypatch.setattr(storage.Image, "open", open_and_stall_once)
    first = _Attempt(slot)
    first.start()
    assert stalled.wait(timeout=30)
    time.sleep(1.5)
    second = _Attempt(slot)
    second.start()
    assert second.finish() is None
    dataset, row, column = slot
    committed = _slot_state(slot, image_objects, image_events)
    objects = image_objects(dataset)
    cell = Cell.objects.get(dataset=dataset, row=row, column=column)

    resume.set()
    assert first.finish() is None
    assert committed == _slot_state(slot, image_objects, image_events) == (1, 1, 1, 1)
    assert image_objects(dataset) == objects
    assert Cell.objects.get(dataset=dataset, row=row, column=column).value == cell.value


class _WorkerCrash(BaseException):
    """The worker process dies: nothing in the activity handles it."""


@pytest.fixture
def crash_at_the_first_cell_write(monkeypatch):
    # The put and the publish have returned; the cell insert never runs.
    create = Cell.objects.create
    crashes = []

    def create_or_crash(*args, **kwargs):
        if not crashes:
            crashes.append(kwargs.get("row_id"))
            raise _WorkerCrash("worker stopped before writing the cell")
        return create(*args, **kwargs)

    monkeypatch.setattr(Cell.objects, "create", create_or_crash)
    return crashes


def test_huggingface_redelivery_after_publish_without_a_cell_does_not_publish_again(
    monkeypatch,
    import_slot,
    image_objects,
    image_events,
    one_split_image,
    crash_at_the_first_cell_write,
):
    # A crash leaves its claim to expire; a short lease keeps the test fast.
    monkeypatch.setattr(
        hugginface, "_IMAGE_SLOT_LEASE", timedelta(seconds=1), raising=False
    )
    slot = import_slot(DataTypeChoices.IMAGE.value)
    with pytest.raises(_WorkerCrash):
        _import(slot)
    assert crash_at_the_first_cell_write
    assert _slot_state(slot, image_objects, image_events) == (0, 1, 1, 1)
    receipt = _slot_claim(slot)
    assert receipt is not None, "the published event has no receipt"
    assert receipt.published_at is not None
    assert str(receipt.event_id) == image_events[0].event_id
    assert receipt.cell_id is None

    _import(slot)
    assert _slot_state(slot, image_objects, image_events) == (1, 1, 1, 1)
    dataset, row, column = slot
    cell = Cell.objects.get(dataset=dataset, row=row, column=column)
    assert cell.status == CellStatus.PASS.value
    assert [name for name in image_objects(dataset) if cell.value.endswith(name)]


def test_one_redelivery_settles_the_owed_slot_receipt_exactly_once(
    monkeypatch,
    import_slot,
    image_objects,
    image_events,
    one_split_image,
    crash_at_the_first_cell_write,
):
    # No drain runs here: the redelivery itself settles what the crash owed.
    monkeypatch.setattr(
        hugginface, "_IMAGE_SLOT_LEASE", timedelta(seconds=1), raising=False
    )
    slot = import_slot(DataTypeChoices.IMAGE.value)
    with pytest.raises(_WorkerCrash):
        _import(slot)
    owed = _slot_claim(slot)
    assert owed is not None and owed.cell_id is None
    assert owed.published_at is not None, "the publish left no receipt"
    objects = image_objects(slot[0])

    _import(slot)
    settled = _slot_claim(slot)
    dataset, row, column = slot
    cell = Cell.objects.get(dataset=dataset, row=row, column=column)
    assert (settled.pk, settled.event_id, settled.published_at) == (
        owed.pk,
        owed.event_id,
        owed.published_at,
    )
    assert settled.cell_id == cell.id
    assert settled.claim_token is None
    assert [str(owed.event_id)] == [event.event_id for event in image_events]
    assert image_objects(dataset) == objects

    # A later redelivery finds the slot settled and does nothing.
    _import(slot)
    assert _slot_state(slot, image_objects, image_events) == (1, 1, 1, 1)
    assert _slot_claim(slot).published_at == owed.published_at


@pytest.mark.parametrize("failed_step", ["publish", "cell"])
def test_a_failed_slot_step_and_its_redelivery_leave_one_cell(
    monkeypatch, import_slot, image_objects, image_events, one_split_image, failed_step
):
    # An ordinary error inside the slot is caught by the import, which then
    # fills cells it did not write. A later delivery must not add a second.
    slot = import_slot(DataTypeChoices.IMAGE.value)
    failures = []

    def fail_once(original):
        def step(*args, **kwargs):
            if not failures:
                failures.append(failed_step)
                raise RuntimeError(f"interrupted at the {failed_step} step")
            return original(*args, **kwargs)

        return step

    if failed_step == "publish":
        from model_hub.services import import_image_slots

        monkeypatch.setattr(
            import_image_slots, "publish", fail_once(import_image_slots.publish)
        )
    else:
        monkeypatch.setattr(Cell.objects, "create", fail_once(Cell.objects.create))

    _import(slot)
    assert failures == [failed_step]
    dataset, row, column = slot
    cells = Cell.objects.filter(dataset=dataset, row=row, column=column)
    first = list(cells.values_list("id", "status"))
    assert len(first) == 1
    published = len(image_events)

    _import(slot)
    assert list(cells.values_list("id", "status")) == first
    assert len(image_objects(dataset)) == 1
    assert len(image_events) == published <= 1
    if failed_step == "cell":
        # The object is stored and its usage published: show it.
        assert first[0][1] == CellStatus.PASS.value
        assert [n for n in image_objects(dataset) if cells.get().value.endswith(n)]


def _png(color, size):
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def _stored_bytes(url):
    bucket = storage.UPLOAD_BUCKET_NAME
    response = storage.get_storage_client().get_object(
        bucket, storage_client.extract_object_key(url, bucket)
    )
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def _db_value(sql, params=()):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()[0]


def _wait_until(predicate, why, timeout=30):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, why
        time.sleep(0.02)


# Attempt 1 ("stalled") reads these bytes; every later attempt reads the
# other ones, as an unpinned split can serve different bytes on a retry.
_STALLED_BYTES = _png("red", (1, 1))
_TAKEOVER_BYTES = _png("blue", (11, 13))


def _late_put_after_takeover(monkeypatch, slot):
    """The holder stalls inside its put past the lease. The database ends
    its session, another attempt takes the slot over and commits, and the
    stalled put then completes with different bytes. Returns the committed
    (cell, claim) as they were before the late put landed."""
    monkeypatch.setattr(
        hugginface, "_IMAGE_SLOT_LEASE", timedelta(seconds=1), raising=False
    )

    def load_split(*args, **kwargs):
        stalled = threading.current_thread().name == "stalled"
        data = _STALLED_BYTES if stalled else _TAKEOVER_BYTES
        return [{"image": base64.b64encode(data).decode("ascii")}]

    monkeypatch.setattr(hugginface, "load_hf_dataset_with_retries", load_split)
    put_object = Minio.put_object
    parked = threading.Event()
    resume = threading.Event()
    late_puts = []
    session = []

    def put(self, *args, **kwargs):
        # The put runs on the import's worker thread: tell the stalled
        # attempt's put by its bytes.
        stalled = kwargs.get("length") == len(_STALLED_BYTES)
        if stalled and not parked.is_set():
            session.append(_db_value("SELECT pg_backend_pid()"))
            parked.set()
            resume.wait(timeout=60)
            result = put_object(self, *args, **kwargs)
            late_puts.append(kwargs["object_name"])
            return result
        return put_object(self, *args, **kwargs)

    monkeypatch.setattr(Minio, "put_object", put)
    stalled = _Attempt(slot)
    stalled.name = "stalled"
    stalled.start()
    try:
        assert parked.wait(timeout=30)
        held = _slot_claim(slot)
        assert held.claim_token is not None and held.image_url is None
        _wait_until(
            lambda: _db_value("SELECT clock_timestamp()") >= held.lease_expires_at,
            "the stalled holder's lease did not expire",
        )
        _wait_until(
            lambda: not _db_value(
                "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE pid = %s)", session
            ),
            "the stalled holder's session was not ended",
        )
        takeover = _Attempt(slot)
        takeover.name = "takeover"
        takeover.start()
        assert takeover.finish() is None
        dataset, row, column = slot
        cell = Cell.objects.get(dataset=dataset, row=row, column=column)
        claim = _slot_claim(slot)
        assert _stored_bytes(cell.value) == _TAKEOVER_BYTES
    finally:
        resume.set()
    stalled.finish()
    assert len(late_puts) == 1, "the stalled put did not complete"
    return cell, claim


def test_a_put_landing_after_the_takeover_commits_leaves_the_committed_image(
    monkeypatch, import_slot, image_objects, image_events
):
    slot = import_slot(DataTypeChoices.IMAGE.value)
    cell, claim = _late_put_after_takeover(monkeypatch, slot)
    dataset, row, column = slot

    final = Cell.objects.get(dataset=dataset, row=row, column=column)
    assert (final.id, final.value, final.status) == (
        cell.id,
        cell.value,
        CellStatus.PASS.value,
    )
    assert _stored_bytes(final.value) == _TAKEOVER_BYTES, (
        "a stale put replaced the committed cell's image bytes"
    )
    settled = _slot_claim(slot)
    assert (settled.cell_id, settled.image_url) == (final.id, final.value)
    assert final.value.endswith(f"/{settled.stored_key}")
    assert [(e.event_id, e.amount) for e in image_events] == [
        (str(settled.event_id), len(_TAKEOVER_BYTES))
    ]
    # The late put only left its own attempt's key under the slot's prefix.
    others = [key for key in image_objects(dataset) if key != settled.stored_key]
    assert all(key.startswith(settled.object_prefix) for key in others)


def test_one_attempt_stores_one_object_under_its_recorded_key(
    import_slot, image_objects, image_events, one_split_image
):
    slot = import_slot(DataTypeChoices.IMAGE.value)
    _import(slot)
    assert _slot_state(slot, image_objects, image_events) == (1, 1, 1, 1)
    dataset, row, column = slot
    cell = Cell.objects.get(dataset=dataset, row=row, column=column)
    claim = _slot_claim(slot)
    assert list(image_objects(dataset)) == [claim.stored_key]
    assert claim.stored_key.startswith(claim.object_prefix)
    assert cell.value.endswith(f"/{claim.stored_key}")
    assert claim.cell_id == cell.id
    assert image_events[0].event_id == str(claim.event_id)


def test_a_redelivery_after_the_commit_reuses_the_recorded_key(
    monkeypatch, import_slot, image_objects, image_events, one_split_image
):
    slot = import_slot(DataTypeChoices.IMAGE.value)
    _import(slot)
    dataset, row, column = slot
    objects = image_objects(dataset)
    claim = _slot_claim(slot)
    cell = Cell.objects.get(dataset=dataset, row=row, column=column)

    monkeypatch.setattr(
        hugginface,
        "load_hf_dataset_with_retries",
        lambda *_, **__: [{"image": _image("blue")}],
    )
    _import(slot)
    assert image_objects(dataset) == objects == {claim.stored_key: objects[claim.stored_key]}
    assert _slot_claim(slot).stored_key == claim.stored_key
    assert Cell.objects.get(dataset=dataset, row=row, column=column).value == cell.value
    assert _slot_state(slot, image_objects, image_events) == (1, 1, 1, 1)


def _objects_under(prefix):
    client = storage.get_storage_client()
    return [
        obj.object_name
        for obj in client.list_objects(
            storage.UPLOAD_BUCKET_NAME, prefix=prefix, recursive=True
        )
    ]


def _slot_with_an_uncommitted_object(monkeypatch, slot):
    _late_put_after_takeover(monkeypatch, slot)
    claim = _slot_claim(slot)
    under = _objects_under(claim.object_prefix)
    assert claim.stored_key in under
    assert len(under) == 2, "the late put left no uncommitted object"
    return claim


def test_deleting_the_row_removes_every_object_under_its_image_slot(
    monkeypatch, import_slot, image_objects, image_events
):
    slot = import_slot(DataTypeChoices.IMAGE.value)
    claim = _slot_with_an_uncommitted_object(monkeypatch, slot)
    other = import_slot(DataTypeChoices.IMAGE.value)
    _import(other)
    kept = image_objects(other[0])
    assert len(kept) == 1

    dataset, row, column = slot
    Row.all_objects.filter(pk=row.pk).delete()
    assert _objects_under(claim.object_prefix) == []
    assert image_objects(dataset) == {}
    # Another dataset's slot is untouched.
    assert image_objects(other[0]) == kept


# The tenant's cascade reaches every application's tables.
@pytest.mark.django_db(transaction=True)
def test_erasing_the_tenant_removes_every_object_under_its_image_slots(
    monkeypatch, import_slot, image_objects, image_events
):
    from accounts.models import Organization
    from accounts.services.hard_erase import authorized_scope

    slot = import_slot(DataTypeChoices.IMAGE.value)
    claim = _slot_with_an_uncommitted_object(monkeypatch, slot)
    dataset = slot[0]
    organization_id = dataset.organization_id

    with authorized_scope([organization_id], using="default"):
        Organization.objects.filter(pk=organization_id).delete()
    assert not Organization.objects.filter(pk=organization_id).exists()
    assert _objects_under(claim.object_prefix) == []
    assert image_objects(dataset) == {}


def test_tidying_a_slot_removes_only_old_uncommitted_objects(
    monkeypatch, import_slot, image_objects, image_events
):
    from model_hub.services import import_image_slots

    slot = import_slot(DataTypeChoices.IMAGE.value)
    claim = _slot_with_an_uncommitted_object(monkeypatch, slot)
    monkeypatch.setattr(import_image_slots, "ORPHAN_CLOCK_MARGIN", timedelta(0))
    lease = timedelta(seconds=30)
    # Younger than the lease: kept.
    assert import_image_slots.remove_uncommitted_objects(claim.pk, lease) == 0
    assert len(_objects_under(claim.object_prefix)) == 2

    time.sleep(1.2)
    assert (
        import_image_slots.remove_uncommitted_objects(claim.pk, timedelta(seconds=1))
        == 1
    )
    assert _objects_under(claim.object_prefix) == [claim.stored_key]
    # The recorded key is never removed, however old.
    assert (
        import_image_slots.remove_uncommitted_objects(claim.pk, timedelta(seconds=1))
        == 0
    )
    cell = Cell.objects.get(dataset=slot[0], row=slot[1], column=slot[2])
    assert _stored_bytes(cell.value) == _TAKEOVER_BYTES


def test_a_stop_after_storing_and_its_redelivery_leave_one_object(
    monkeypatch, import_slot, image_objects, image_events, one_split_image
):
    # The worker stops after its object is stored, before the put is recorded.
    # The redelivery stores under its own key once the lease has run out; the
    # first attempt's unrecorded object is then older than the lease and goes.
    monkeypatch.setattr(
        hugginface, "_IMAGE_SLOT_LEASE", timedelta(seconds=1), raising=False
    )
    slot = import_slot(DataTypeChoices.IMAGE.value)
    put_object = Minio.put_object
    stops = []

    def put_then_stop(self, *args, **kwargs):
        result = put_object(self, *args, **kwargs)
        if not stops:
            stops.append(kwargs["object_name"])
            raise _WorkerCrash("worker stopped after storing the object")
        return result

    monkeypatch.setattr(Minio, "put_object", put_then_stop)
    with pytest.raises(_WorkerCrash):
        _import(slot)
    assert _slot_state(slot, image_objects, image_events) == (0, 1, 0, 0)

    _import(slot)
    assert _slot_state(slot, image_objects, image_events) == (1, 1, 1, 1)
    claim = _slot_claim(slot)
    dataset, row, column = slot
    cell = Cell.objects.get(dataset=dataset, row=row, column=column)
    assert list(image_objects(dataset)) == [claim.stored_key] != stops
    assert cell.value.endswith(f"/{claim.stored_key}")
