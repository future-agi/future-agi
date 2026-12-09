"""The durable sweep reclaims deleted image slots without breaking restores."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
from django.db import connection, transaction
from django.db.models import Q
from minio import Minio

from model_hub.models.choices import DataTypeChoices
from model_hub.models.dataset_imports import ImportImageSlotClaim
from model_hub.models.develop_dataset import Cell, Row
from model_hub.services import dataset_imports, import_image_slots
from model_hub.tests.test_image_upload_worker_redrive import (
    _Attempt,
    _db_value,
    _import,
    _objects_under,
    _slot_claim,
    _stored_bytes,
    _wait_until,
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
from tfc.temporal.schedules import model_hub as schedules
from tfc.temporal.schedules import retention
from tfc.utils import storage

pytestmark = [
    pytest.mark.requires_ee,
    pytest.mark.django_db(transaction=True, available_apps=["model_hub"]),
]


@pytest.fixture
def image_slot(monkeypatch, import_slot, image_objects, image_events, one_split_image):
    monkeypatch.setattr(hugginface, "_IMAGE_SLOT_LEASE", timedelta(seconds=1))
    return lambda: import_slot(DataTypeChoices.IMAGE.value)


def _commit_image(slot):
    _import(slot)
    claim = _slot_claim(slot)
    assert claim is not None and claim.cell_id is not None
    assert claim.stored_key and _objects_under(claim.object_prefix) == [
        claim.stored_key
    ]
    return claim


def _put_orphan(claim):
    key = claim.object_prefix + "synthetic-late-attempt"
    data = b"synthetic uncommitted object"
    storage.get_storage_client().put_object(
        storage.UPLOAD_BUCKET_NAME, key, BytesIO(data), len(data)
    )
    assert key != claim.stored_key
    return key


def _db_now():
    return _db_value("SELECT clock_timestamp()")


def _claim_row(claim):
    return ImportImageSlotClaim.objects.filter(pk=claim.pk)


def _delete_with_sql(row):
    # Deliberately bypass Django's collector and its post_delete receiver.
    quote = connection.ops.quote_name
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            f"DELETE FROM {quote(Cell._meta.db_table)} WHERE row_id = %s", [row.pk]
        )
        assert cursor.rowcount == 1
        cursor.execute(
            f"DELETE FROM {quote(Row._meta.db_table)} WHERE id = %s", [row.pk]
        )
        assert cursor.rowcount == 1


def test_sweep_purges_a_raw_sql_deleted_rows_objects_then_reaps_its_claim(image_slot):
    slot = image_slot()
    claim = _commit_image(slot)
    orphan = _put_orphan(claim)
    _delete_with_sql(slot[1])
    assert set(_objects_under(claim.object_prefix)) == {claim.stored_key, orphan}

    import_image_slots.sweep_orphaned_slots()

    assert _objects_under(claim.object_prefix) == []
    assert _claim_row(claim).exists()
    # Two days after the current DB clock, the latest put can no longer land.
    import_image_slots.sweep_orphaned_slots(now=_db_now() + timedelta(days=2))
    assert not _claim_row(claim).exists()


def test_sweep_removes_a_put_that_lands_after_the_physical_delete_commits(
    image_slot, monkeypatch
):
    slot = image_slot()
    row = slot[1]
    put_object = Minio.put_object
    parked = threading.Event()
    resume = threading.Event()
    sessions = []
    landed = []

    def put_after_delete(self, *args, **kwargs):
        sessions.append(_db_value("SELECT pg_backend_pid()"))
        parked.set()
        assert resume.wait(timeout=12), "the deleting thread did not release the put"
        result = put_object(self, *args, **kwargs)
        landed.append(True)
        return result

    monkeypatch.setattr(Minio, "put_object", put_after_delete)
    attempt = _Attempt(slot)
    attempt.start()
    try:
        assert parked.wait(timeout=5), "the importer did not enter its put"
        claim = _slot_claim(slot)
        assert claim is not None and claim.claim_token is not None
        _wait_until(
            lambda: (
                not _db_value(
                    "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE pid = %s)",
                    sessions,
                )
            ),
            "the parked holder's database session did not expire",
            timeout=5,
        )
        Row.all_objects.filter(pk=row.pk).delete()
        assert not Row.all_objects.filter(pk=row.pk).exists()
        assert _objects_under(claim.object_prefix) == []
    finally:
        resume.set()
        assert attempt.finish(timeout=10) is None
    assert landed == [True] and len(_objects_under(claim.object_prefix)) == 1

    import_image_slots.sweep_orphaned_slots()

    assert _objects_under(claim.object_prefix) == []


@pytest.mark.django_db(transaction=True)
def test_sweep_reaps_claims_and_objects_after_tenant_hard_erase(image_slot):
    from accounts.models import Organization
    from accounts.services.hard_erase import authorized_scope

    slot = image_slot()
    dataset = slot[0]
    claim = _commit_image(slot)
    _put_orphan(claim)
    claims = ImportImageSlotClaim.objects.filter(dataset_id=dataset.pk)

    with authorized_scope([dataset.organization_id], using="default"):
        Organization.objects.filter(pk=dataset.organization_id).delete()
    assert not Organization.objects.filter(pk=dataset.organization_id).exists()

    # Simulate the sweep two days after the DB clock, past the put landing bound.
    import_image_slots.sweep_orphaned_slots(now=_db_now() + timedelta(days=2))

    assert not claims.exists()
    assert _objects_under(claim.object_prefix) == []


@pytest.mark.parametrize("target_index", [1, 0], ids=["row", "dataset"])
@pytest.mark.parametrize("age_days", [1, None], ids=["one-day", "no-deletion-time"])
def test_sweep_preserves_restorable_images_bytes_and_claims(
    image_slot, target_index, age_days
):
    slot = image_slot()
    claim = _commit_image(slot)
    before = _claim_row(claim).values().get()
    image = _stored_bytes(claim.image_url)
    assert image
    target = slot[target_index]
    deleted_at = _db_now() - timedelta(days=age_days) if age_days is not None else None
    assert (
        type(target)
        ._base_manager.filter(pk=target.pk)
        .update(deleted=True, deleted_at=deleted_at)
        == 1
    )

    import_image_slots.sweep_orphaned_slots()

    assert _objects_under(claim.object_prefix) == [claim.stored_key]
    assert _stored_bytes(claim.image_url) == image
    assert _claim_row(claim).values().get() == before


def test_sweep_purges_images_for_a_row_soft_deleted_beyond_retention(image_slot):
    slot = image_slot()
    claim = _commit_image(slot)
    row = slot[1]
    assert (
        Row._base_manager.filter(pk=row.pk).update(
            deleted=True, deleted_at=_db_now() - timedelta(days=91)
        )
        == 1
    )

    import_image_slots.sweep_orphaned_slots()

    assert _objects_under(claim.object_prefix) == []
    assert Row._base_manager.filter(pk=row.pk, deleted=True).exists()


def test_sweep_leaves_both_keys_and_the_claim_for_a_live_target(image_slot):
    claim = _commit_image(image_slot())
    orphan = _put_orphan(claim)
    before = _claim_row(claim).values().get()

    import_image_slots.sweep_orphaned_slots()

    assert set(_objects_under(claim.object_prefix)) == {claim.stored_key, orphan}
    assert _claim_row(claim).values().get() == before


def test_sweep_catches_late_orphans_and_retains_the_claim_until_the_landing_bound(
    image_slot,
):
    slot = image_slot()
    claim = _commit_image(slot)
    _delete_with_sql(slot[1])

    import_image_slots.sweep_orphaned_slots()
    assert _objects_under(claim.object_prefix) == []
    assert _claim_row(claim).exists()

    orphan = _put_orphan(claim)
    assert _objects_under(claim.object_prefix) == [orphan]
    end = claim.lease_granted_until + import_image_slots.PUT_LANDING_BOUND
    # Advance the sweep time to either side of the last possible put landing.
    import_image_slots.sweep_orphaned_slots(now=end - timedelta(seconds=1))
    assert _objects_under(claim.object_prefix) == []
    assert _claim_row(claim).exists()

    import_image_slots.sweep_orphaned_slots(now=end + timedelta(seconds=1))
    assert not _claim_row(claim).exists()
    assert _objects_under(claim.object_prefix) == []


def _deleted_claims(image_slot, count):
    claims = []
    for _ in range(count):
        slot = image_slot()
        claim = _commit_image(slot)
        _delete_with_sql(slot[1])
        claims.append(claim)
    return claims


def test_concurrent_sweeps_remove_each_deleted_claim_exactly_once(
    image_slot, monkeypatch
):
    claims = _deleted_claims(image_slot, 2)
    sweep = import_image_slots.sweep_orphaned_slots
    # Simulate a sweep two days after the DB clock so both claims can be reaped.
    now = _db_now() + timedelta(days=2)
    list_objects = Minio.list_objects
    both_listing = threading.Barrier(2)
    local = threading.local()

    def list_with_overlap(self, *args, **kwargs):
        if not getattr(local, "listed", False):
            local.listed = True
            both_listing.wait(timeout=5)
        return list_objects(self, *args, **kwargs)

    def sweep_in_thread():
        try:
            return sweep(now=now, batch_size=1)
        finally:
            connection.close()

    with monkeypatch.context() as patch:
        patch.setattr(Minio, "list_objects", list_with_overlap)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(sweep_in_thread) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]

    assert [result["claims_removed"] for result in results] == [1, 1]
    assert [result["objects_removed"] for result in results] == [1, 1]
    assert all(not result["kept"] for result in results)
    for claim in claims:
        assert not _claim_row(claim).exists()
        assert _objects_under(claim.object_prefix) == []


def test_one_batch_sweep_handles_one_deleted_slot_and_repeats_finish_the_rest(
    image_slot,
):
    claims = _deleted_claims(image_slot, 3)
    # Advance the DB clock reading so each run can remove its one claim as well.
    now = _db_now() + timedelta(days=2)
    for remaining in (2, 1, 0):
        result = import_image_slots.sweep_orphaned_slots(
            now=now, batch_size=1, max_batches=1
        )

        assert (
            result["claims"]
            == result["claims_removed"]
            == result["objects_removed"]
            == 1
        )
        assert sum(_claim_row(claim).exists() for claim in claims) == remaining
        assert (
            sum(len(_objects_under(claim.object_prefix)) for claim in claims)
            == remaining
        )


def test_sweep_has_one_default_queue_schedule_and_uses_the_platform_retention_horizon():
    activity_name = dataset_imports.sweep_import_image_slots._activity_name
    entries = [
        entry
        for entry in schedules.MODEL_HUB_SCHEDULES
        if entry.activity_name == activity_name
    ]
    assert len(entries) == 1
    assert entries[0].queue == "default"
    assert entries[0].interval_seconds == 3600
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert retention.SOFT_DELETE_RETENTION >= timedelta(days=90)
    assert (
        now - import_image_slots._soft_delete_horizon(now)
        == retention.SOFT_DELETE_RETENTION
    )


def test_sweep_rechecks_the_target_under_lock_and_spares_a_restored_row(
    monkeypatch, image_slot
):
    # The candidate query ran before a restore committed: the sweep's own
    # recheck under the target's lock sees the row live and keeps every key.
    slot = image_slot()
    claim = _commit_image(slot)
    rows = Row.all_objects.filter(pk=slot[1].pk)
    rows.update(deleted=True, deleted_at=_db_now() - timedelta(days=91))
    rows.update(deleted=False, deleted_at=None)

    monkeypatch.setattr(import_image_slots, "_target_gone", lambda horizon: Q())

    result = import_image_slots.sweep_orphaned_slots(now=_db_now() + timedelta(days=2))

    assert result["kept"] == {"target_live": 1}
    assert _objects_under(claim.object_prefix) == [claim.stored_key]
    assert _claim_row(claim).exists()


def test_sweep_never_lists_a_prefix_wider_than_its_slot(image_slot):
    # A claim whose recorded prefix is its dataset's (or the bucket's image)
    # prefix must not reach a live sibling slot's objects.
    live = image_slot()
    live_claim = _commit_image(live)
    gone = image_slot()
    gone_claim = _commit_image(gone)
    _delete_with_sql(gone[1])
    for wide in (f"images/{live[0].id}/", "images/"):
        _claim_row(gone_claim).update(dataset_id=live[0].id, object_prefix=wide)

        result = import_image_slots.sweep_orphaned_slots(
            now=_db_now() + timedelta(days=2)
        )

        assert result["kept"] == {"unlisted": 1}
        assert _objects_under(live_claim.object_prefix) == [live_claim.stored_key]
        assert _claim_row(gone_claim).exists()


def test_the_scheduled_sweep_fails_for_a_retry_when_it_left_objects(
    monkeypatch, image_slot
):
    slot = image_slot()
    claim = _commit_image(slot)
    _delete_with_sql(slot[1])

    def unavailable(*args, **kwargs):
        raise RuntimeError("synthetic store outage")

    with (
        monkeypatch.context() as patch,
        pytest.raises(RuntimeError, match="remove_failed"),
    ):
        patch.setattr(storage.get_storage_client(), "remove_object", unavailable)
        dataset_imports.sweep_import_image_slots.run_sync()
    assert _objects_under(claim.object_prefix) == [claim.stored_key]
