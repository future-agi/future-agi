from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO
from uuid import uuid4

import pytest
from django.db import transaction
from minio import Minio
from structlog.testing import capture_logs

from model_hub.models.choices import DataTypeChoices
from model_hub.models.dataset_imports import ImportImageSlotClaim
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.services import import_image_slots
from model_hub.tests.test_image_upload_worker_redrive import (
    _import,
    _objects_under,
    _slot_claim,
)
from model_hub.tests.test_image_upload_worker_redrive import (
    image_events as image_events,
)
from model_hub.tests.test_image_upload_worker_redrive import (
    image_objects as image_objects,
)
from model_hub.tests.test_image_upload_worker_redrive import (
    import_slot as import_slot,
)
from model_hub.tests.test_image_upload_worker_redrive import (
    one_split_image as one_split_image,
)
from model_hub.views.utils import hugginface
from tfc.utils import storage

pytestmark = [
    pytest.mark.requires_ee,
    pytest.mark.django_db(transaction=True, available_apps=["model_hub"]),
]


@pytest.fixture
def stored_slot(monkeypatch, import_slot, image_objects, image_events, one_split_image):
    monkeypatch.setattr(hugginface, "_IMAGE_SLOT_LEASE", timedelta(seconds=1))

    def create():
        slot = import_slot(DataTypeChoices.IMAGE.value)
        _import(slot)
        claim = _slot_claim(slot)
        assert claim.cell_id is not None
        assert _objects_under(claim.object_prefix) == [claim.stored_key]

        # Seed an unrecorded attempt's object directly: these tests start at purge.
        data = b"synthetic unrecorded object"
        storage.get_storage_client().put_object(
            storage.UPLOAD_BUCKET_NAME,
            f"{claim.object_prefix}{uuid4()}",
            BytesIO(data),
            length=len(data),
        )
        assert len(_objects_under(claim.object_prefix)) == 2
        return slot, claim

    return create


class _StoreUnavailable(RuntimeError):
    pass


@contextmanager
def _fail_removals(monkeypatch, prefix):
    remove_object = Minio.remove_object
    attempted = set()

    def fail_under_prefix(self, bucket_name, object_name, *args, **kwargs):
        if object_name.startswith(prefix):
            attempted.add(object_name)
            raise _StoreUnavailable("synthetic remove failure")
        return remove_object(self, bucket_name, object_name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Minio, "remove_object", fail_under_prefix)
        yield attempted


def test_failed_row_purge_leaves_a_committed_delete_for_one_sweep(
    monkeypatch, stored_slot
):
    (_, row, _), claim = stored_slot()
    prefix = claim.object_prefix
    before = set(_objects_under(prefix))

    with _fail_removals(monkeypatch, prefix) as attempted:
        Row.all_objects.filter(pk=row.pk).delete()

    assert not Row.all_objects.filter(pk=row.pk).exists()
    assert attempted == set(_objects_under(prefix)) == before

    import_image_slots.sweep_orphaned_slots()

    assert not _objects_under(prefix)


def test_failed_dataset_purge_does_not_stop_the_next_dataset_purge(
    monkeypatch, stored_slot
):
    (first, _, _), first_claim = stored_slot()
    (second, _, _), second_claim = stored_slot()
    first_before = set(_objects_under(first_claim.object_prefix))
    caller_error = None

    with _fail_removals(monkeypatch, first_claim.object_prefix) as attempted:
        try:
            with transaction.atomic():
                Dataset.all_objects.filter(pk=first.pk).delete()
                Dataset.all_objects.filter(pk=second.pk).delete()
                assert not attempted, "the purge ran before commit"
        except _StoreUnavailable as error:
            caller_error = error

    assert not Dataset.all_objects.filter(pk__in=[first.pk, second.pk]).exists()
    assert not _objects_under(second_claim.object_prefix), "the next purge did not run"
    assert caller_error is None
    assert attempted == set(_objects_under(first_claim.object_prefix)) == first_before


def test_slot_purge_skips_an_unlistable_prefix_and_reports_it(stored_slot):
    _, good = stored_slot()
    bad = ImportImageSlotClaim.objects.create(
        dataset_id=good.dataset_id,
        row_id=good.row_id,
        column_id=good.column_id,
        slot=1,
        event_id=uuid4(),
        object_prefix="bad-prefix",
    )
    claims = ImportImageSlotClaim.objects.filter(pk__in=[bad.pk, good.pk]).order_by(
        "object_prefix"
    )
    # At PREV, accept the ValueError long enough to check whether the next
    # prefix was purged; at tip, require the aggregate exception.
    error_class = getattr(import_image_slots, "SlotPurgeIncomplete", ValueError)
    with capture_logs() as logs, pytest.raises(error_class) as caught:
        import_image_slots.delete_slot_objects(claims)

    assert not _objects_under(good.object_prefix), "the next slot was not purged"
    assert isinstance(caught.value, import_image_slots.SlotPurgeIncomplete)
    assert any(
        entry.get("log_level") == "warning"
        and entry.get("event") == "import_image_slot_purge_skipped"
        and entry.get("reason") == "unlisted"
        and entry.get("claim") == str(bad.pk)
        for entry in logs
    )


def test_failed_purge_keeps_a_later_unrelated_commit_callback(monkeypatch, stored_slot):
    (_, row, _), claim = stored_slot()
    sentinel = []
    caller_error = None

    with _fail_removals(monkeypatch, claim.object_prefix) as attempted:
        try:
            with transaction.atomic():
                Row.all_objects.filter(pk=row.pk).delete()
                transaction.on_commit(lambda: sentinel.append("ran"))
                assert not sentinel
        except _StoreUnavailable as error:
            caller_error = error

    assert attempted, "the purge was never attempted"
    assert sentinel == ["ran"], "the later on_commit callback did not run"
    assert caller_error is None


def test_slot_purge_never_lists_a_prefix_wider_than_its_slot(stored_slot):
    live, live_claim = stored_slot()
    _gone, gone_claim = stored_slot()
    live_keys = sorted(_objects_under(live_claim.object_prefix))
    for wide in (f"images/{live[0].id}/", "images/"):
        ImportImageSlotClaim.objects.filter(pk=gone_claim.pk).update(
            dataset_id=live[0].id, object_prefix=wide
        )
        with pytest.raises(import_image_slots.SlotPurgeIncomplete):
            import_image_slots.delete_slot_objects(
                ImportImageSlotClaim.objects.filter(pk=gone_claim.pk)
            )
        assert sorted(_objects_under(live_claim.object_prefix)) == live_keys


def test_a_failed_claim_lookup_does_not_fail_the_delete(monkeypatch, stored_slot):
    slot, claim = stored_slot()
    from django.db.models import QuerySet

    exists = QuerySet.exists

    def lookup_fails(queryset):
        if queryset.model is ImportImageSlotClaim:
            raise RuntimeError("synthetic lookup failure")
        return exists(queryset)

    monkeypatch.setattr(QuerySet, "exists", lookup_fails)
    with transaction.atomic():
        Row.all_objects.filter(pk=slot[1].pk).delete()
    assert not Row.all_objects.filter(pk=slot[1].pk).exists()
    # The purge was scheduled anyway and ran after the commit.
    assert _objects_under(claim.object_prefix) == []
