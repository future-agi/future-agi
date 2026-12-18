"""Per-slot claims for imported images.

An imported image slot (dataset, row, column, slot index) must end with one
stored object, one cell and one usage event, however many attempts overlap
or are redelivered. Each attempt first takes the slot's claim: the row is
inserted if absent and locked, and the attempt gets a fresh claim token with
a lease. Every later step (put, publish, cell) runs under the row lock and
only while the token still holds the claim, so an attempt that stalled past
its lease and was taken over writes nothing.

Each attempt stores its object under its own key, the slot's prefix plus
its claim token, so a put that lands after its attempt lost the claim can
never replace the object another attempt committed: it only leaves an
uncommitted key under the prefix. The key recorded with the put is the only
one the cell and the usage event reference.

The claim row is also the usage receipt. The put records the object URL, its
key and its amount, which is the owed usage. The publish runs only while that is
unpublished and sets published_at in the same step, before the cell is
written. A redelivery after a failure therefore reuses the object, and
publishes only if the receipt is still owed.
"""

import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import structlog
from django.db import OperationalError, connection, transaction
from django.db.models import Q

from model_hub.models.dataset_imports import ImportImageSlotClaim

logger = structlog.get_logger(__name__)

DEFAULT_LEASE = timedelta(seconds=120)
# How long one attempt waits on a locked claim row before checking again.
_LOCK_WAIT = timedelta(seconds=2)
_POLL_SECONDS = 0.2
_LOCK_NOT_AVAILABLE = "55P03"
_DEADLOCK_DETECTED = "40P01"


class SlotClaimLost(Exception):
    """This attempt no longer holds the slot. The step wrote nothing."""


class SlotTargetMissing(Exception):
    """The slot's dataset, row or column does not exist. No claim was taken
    and nothing may be stored for it."""


class _TargetBusy(Exception):
    """A delete (or another FOR UPDATE lock) holds the slot's dataset, row or
    column. Nothing was taken; look again once it is done."""


@dataclass
class SlotClaim:
    pk: uuid.UUID
    token: uuid.UUID
    lease: timedelta
    event_id: str
    object_prefix: str
    image_url: str | None
    amount: int | None
    published: bool


def _milliseconds(delta):
    return f"{max(int(delta.total_seconds() * 1000), 1)}ms"


def _set_local(cursor, name, value):
    cursor.execute("SELECT set_config(%s, %s, true)", [name, value])


def _db_now(cursor):
    # The database clock: every attempt compares leases against one clock.
    cursor.execute("SELECT clock_timestamp()")
    return cursor.fetchone()[0]


def _sqlstate(error):
    cause = error.__cause__
    return getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)


def _lock_not_available(error):
    return _sqlstate(error) == _LOCK_NOT_AVAILABLE


def _hold_target(cursor, dataset_id, row_id, column_id):
    """Hold the slot's row, column and dataset against a physical delete
    until this transaction ends, or raise SlotTargetMissing if one of them
    does not exist (or the row or column is not in the dataset).

    FOR KEY SHARE conflicts only with a delete or a key change, so ordinary
    updates and other attempts are not blocked. A delete that has already
    committed is seen as missing; one that starts later waits for this
    transaction, and then finds the claim it took. The locks are taken with
    NOWAIT: a delete in progress raises _TargetBusy at once, so this never
    waits while holding a lock and can never close a deadlock with a delete
    or erase, whatever order it locks the tables in.
    Returns the dataset's organization id.
    """
    from model_hub.models.develop_dataset import Column, Dataset, Row

    quote = connection.ops.quote_name
    try:
        # A savepoint, so a busy lock leaves the caller's transaction usable.
        with transaction.atomic():
            for model, pk in ((Row, row_id), (Column, column_id)):
                cursor.execute(
                    f"SELECT 1 FROM {quote(model._meta.db_table)} "  # noqa: S608 - only quoted internal table names and int(limit); values are bound params
                    "WHERE id = %s AND dataset_id = %s FOR KEY SHARE NOWAIT",
                    [pk, dataset_id],
                )
                if cursor.fetchone() is None:
                    raise SlotTargetMissing()
            cursor.execute(
                f"SELECT organization_id FROM {quote(Dataset._meta.db_table)} "  # noqa: S608 - only quoted internal table names and int(limit); values are bound params
                "WHERE id = %s FOR KEY SHARE NOWAIT",
                [dataset_id],
            )
            found = cursor.fetchone()
    except OperationalError as error:
        if not _lock_not_available(error):
            raise
        raise _TargetBusy() from error
    if found is None:
        raise SlotTargetMissing()
    return found[0]


def _snapshot(row, lease):
    return SlotClaim(
        pk=row.pk,
        token=row.claim_token,
        lease=lease,
        event_id=str(row.event_id),
        object_prefix=row.object_prefix,
        image_url=row.image_url,
        amount=row.amount,
        published=row.published_at is not None,
    )


def _grant(row, until):
    """Record a lease granted on the slot. lease_granted_until only grows."""
    if row.lease_granted_until is None or row.lease_granted_until < until:
        row.lease_granted_until = until


def attempt_key(claim):
    """The object key only this claim token may write."""
    return f"{claim.object_prefix}{claim.token}"


def acquire(dataset_id, row_id, column_id, slot, *, event_id, object_prefix, lease):
    """Take the claim on one slot, waiting while another attempt holds it.

    Returns a SlotClaim, or None once the slot's cell is committed. A live
    claim held by another attempt is waited for until it completes or its
    lease expires; an expired claim is taken over with a new token. Raises
    SlotTargetMissing, taking no claim, if the slot's dataset, row or column
    does not exist.
    """
    identity = {
        "dataset_id": dataset_id,
        "row_id": row_id,
        "column_id": column_id,
        "slot": slot,
    }
    while True:
        wait = _POLL_SECONDS
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    _set_local(cursor, "lock_timeout", _milliseconds(_LOCK_WAIT))
                    _set_local(
                        cursor,
                        "idle_in_transaction_session_timeout",
                        _milliseconds(lease),
                    )
                    organization_id = _hold_target(
                        cursor, dataset_id, row_id, column_id
                    )
                ImportImageSlotClaim.objects.bulk_create(
                    [
                        ImportImageSlotClaim(
                            **identity,
                            event_id=event_id,
                            object_prefix=object_prefix,
                            organization_id=organization_id,
                        )
                    ],
                    ignore_conflicts=True,
                )
                row = ImportImageSlotClaim.objects.select_for_update().get(**identity)
                with connection.cursor() as cursor:
                    now = _db_now(cursor)
                if row.cell_id is not None:
                    return None
                if row.claim_token is None or row.lease_expires_at <= now:
                    row.claim_token = uuid.uuid4()
                    row.lease_expires_at = now + lease
                    _grant(row, row.lease_expires_at)
                    row.organization_id = organization_id
                    fields = [
                        "claim_token",
                        "lease_expires_at",
                        "lease_granted_until",
                        "organization_id",
                    ]
                    if row.object_prefix != object_prefix and row.image_url is None:
                        # A claim from before per-attempt keys: nothing stored yet.
                        row.object_prefix = object_prefix
                        fields.append("object_prefix")
                    row.save(update_fields=fields)
                    return _snapshot(row, lease)
                wait = (row.lease_expires_at - now).total_seconds()
        except _TargetBusy:
            pass
        except OperationalError as error:
            # Another attempt is inside a step on this slot, or a delete of
            # its target is in progress: look again once it is done.
            if _sqlstate(error) not in (_LOCK_NOT_AVAILABLE, _DEADLOCK_DETECTED):
                raise
        time.sleep(min(max(wait, 0.01), _POLL_SECONDS))


@contextmanager
def _holding(claim):
    """Run one step under the claim's row lock, as its live holder.

    While the row is locked no other attempt can take the claim over. A
    holder that stalls inside a step has its session ended by the database
    after one lease, which releases the lock and discards the step.
    """
    with transaction.atomic():
        with connection.cursor() as cursor:
            _set_local(
                cursor,
                "idle_in_transaction_session_timeout",
                _milliseconds(claim.lease),
            )
            _set_local(cursor, "lock_timeout", _milliseconds(claim.lease))
            try:
                row = (
                    ImportImageSlotClaim.objects.select_for_update()
                    .filter(pk=claim.pk, claim_token=claim.token)
                    .first()
                )
            except OperationalError as error:
                if not _lock_not_available(error):
                    raise
                raise SlotClaimLost() from error
            now = _db_now(cursor)
        if row is None or row.cell_id is not None or row.lease_expires_at <= now:
            raise SlotClaimLost()
        yield row
        if row.claim_token is not None:
            with connection.cursor() as cursor:
                row.lease_expires_at = _db_now(cursor) + claim.lease
            _grant(row, row.lease_expires_at)
        row.save()
    claim.image_url = row.image_url
    claim.amount = row.amount
    claim.published = row.published_at is not None


def record_put(claim, put):
    """Store the slot's object once. ``put(key)`` stores it under this
    attempt's own key and returns (url, amount); amount is None when nothing
    new was stored. A recorded put is never repeated, and its key is the one
    the cell and the event reference."""
    with _holding(claim) as row:
        if row.image_url is None:
            key = attempt_key(claim)
            row.image_url, row.amount = put(key)
            row.stored_key = key if row.amount is not None else None


def publish(claim, emit):
    """Publish the owed usage once and write its receipt in the same step.
    ``emit(amount, event_id)`` raising leaves the usage owed."""
    with _holding(claim) as row:
        if row.published_at is None and row.amount is not None:
            emit(row.amount, str(row.event_id))
            with connection.cursor() as cursor:
                row.published_at = _db_now(cursor)


def commit_cell(claim, write_cell):
    """Write the slot's one cell and settle the claim in one transaction.
    ``write_cell()`` creates the cell and returns its id."""
    with _holding(claim) as row:
        row.cell_id = write_cell()
        row.claim_token = None
        row.lease_expires_at = None


def settle_unwritten(
    dataset_id, row_id, column_id, slot, *, event_id, object_prefix, write_cell
):
    """Write the cell of a slot that no attempt is writing, as its holder.

    For a caller that fills in cells an import did not write. The slot is
    claimed if absent and locked; a slot with a committed cell, or held by a
    live attempt that will write it, is left alone, and so is a slot whose
    dataset, row or column does not exist. ``write_cell(row)`` gets
    the claim row (its recorded put and receipt), creates the one cell and
    returns its id. Returns whether a cell was written.
    """
    identity = {
        "dataset_id": dataset_id,
        "row_id": row_id,
        "column_id": column_id,
        "slot": slot,
    }
    while True:
        try:
            return _settle_unwritten_once(identity, event_id, object_prefix, write_cell)
        except _TargetBusy:
            # A delete of the target is in progress: once it is done the
            # target is either gone or free.
            time.sleep(_POLL_SECONDS)


def _settle_unwritten_once(identity, event_id, object_prefix, write_cell):
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                _set_local(cursor, "lock_timeout", _milliseconds(_LOCK_WAIT))
                organization_id = _hold_target(
                    cursor,
                    identity["dataset_id"],
                    identity["row_id"],
                    identity["column_id"],
                )
            ImportImageSlotClaim.objects.bulk_create(
                [
                    ImportImageSlotClaim(
                        **identity,
                        event_id=event_id,
                        object_prefix=object_prefix,
                        organization_id=organization_id,
                    )
                ],
                ignore_conflicts=True,
            )
            row = ImportImageSlotClaim.objects.select_for_update().get(**identity)
            with connection.cursor() as cursor:
                now = _db_now(cursor)
            if row.cell_id is not None:
                return False
            if row.claim_token is not None and row.lease_expires_at > now:
                return False
            row.cell_id = write_cell(row)
            row.claim_token = None
            row.lease_expires_at = None
            row.organization_id = organization_id
            row.save()
            return True
    except SlotTargetMissing:
        return False
    except OperationalError as error:
        # A live attempt is inside a step on this slot and will write it.
        if not _lock_not_available(error):
            raise
        return False


def release(claim):
    """Give an unfinished slot back after a failed step, so a redelivery does
    not wait for the lease. A claim already taken over is left alone."""
    try:
        ImportImageSlotClaim.objects.filter(
            pk=claim.pk, claim_token=claim.token, cell_id__isnull=True
        ).update(claim_token=None, lease_expires_at=None)
    except Exception:
        logger.exception("import_image_slot_release_failed", claim=str(claim.pk))


# Extra age, beyond the lease, before an uncommitted key may be removed.
# The recorded key and the live token's key are never removed whatever the
# clocks say (the row lock and the token decide that), so this only delays
# the removal of keys that can no longer be recorded.
ORPHAN_CLOCK_MARGIN = timedelta(0)


def _storage():
    from tfc.utils import storage

    return storage.get_storage_client(), storage.UPLOAD_BUCKET_NAME


def _slot_prefix(claim):
    """The claim's slot prefix, ``images/<its dataset id>/<uuid>/``, or None.
    Anything wider (``images/``, the dataset's own prefix) or belonging to
    another dataset is never a slot prefix, so it is never listed."""
    prefix = claim.object_prefix
    parts = prefix.split("/") if isinstance(prefix, str) else []
    if len(parts) != 4 or parts[0] != "images" or parts[3] != "":
        return None
    try:
        if uuid.UUID(parts[1]) != uuid.UUID(str(claim.dataset_id)):
            return None
        if str(uuid.UUID(parts[2])) != parts[2] or str(uuid.UUID(parts[1])) != parts[1]:
            return None
    except ValueError:
        return None
    return prefix


def _keys_under(client, bucket, claim):
    prefix = _slot_prefix(claim)
    if prefix is None:
        # Without a slot prefix the slot's keys cannot be enumerated.
        raise ValueError("an image slot claim has no slot prefix")
    return list(client.list_objects(bucket, prefix=prefix, recursive=True))


def _like_escape(text):
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _cells_referencing(key, *, organization_id, exclude=None, horizon=None, limit=1):
    """Ids of cells whose value contains ``key``: cells of datasets of
    ``organization_id`` (every tenant when it is None), found through their
    row's dataset so a cell with no dataset of its own is found too. A cell
    soft-deleted before ``horizon`` does not count; with no horizon every
    cell that exists counts. ``exclude`` is a
    (row_id, column_id) pair whose cell never counts: the slot's own cell.

    Two branches in one statement (one snapshot): the first matches
    model_hub_cell_value_trgm_idx exactly (live, passing, non-empty cells);
    the second covers every other cell.
    """
    from model_hub.models.develop_dataset import Cell, Dataset, Row

    quote = connection.ops.quote_name
    cell, row, dataset = (quote(model._meta.db_table) for model in (Cell, Row, Dataset))
    where = ["c.value LIKE %s"]
    params = [f"%{_like_escape(key)}%"]
    if organization_id is not None:
        where.append("d.organization_id = %s")
        params.append(organization_id)
    if exclude is not None:
        where.append("NOT (c.row_id = %s AND c.column_id = %s)")
        params.extend(exclude)
    joins = (
        f"FROM {cell} c JOIN {row} r ON r.id = c.row_id "
        f"JOIN {dataset} d ON d.id = r.dataset_id"
    )
    found: list[Any] = []
    branches = [
        (
            "c.deleted = false AND c.status = 'pass' "
            "AND c.value IS NOT NULL AND c.value <> ''",
            [],
        ),
        (
            "NOT (c.deleted = false AND c.status = 'pass') "
            "AND (c.deleted = false OR c.deleted_at IS NULL OR c.deleted_at >= %s)",
            [horizon],
        )
        if horizon is not None
        else ("NOT (c.deleted = false AND c.status = 'pass')", []),
    ]
    # One statement, so both branches read the same snapshot: a cell that
    # moves between them while the check runs is still seen.
    selects = []
    values = []
    for condition, extra in branches:
        selects.append(
            f"(SELECT c.id {joins} WHERE {condition} AND "
            + " AND ".join(where)
            + ("" if limit is None else f" LIMIT {int(limit)}")
            + ")"
        )
        values.extend(extra + params)
    sql = " UNION ALL ".join(selects)
    if limit is not None:
        sql = f"SELECT id FROM ({sql}) AS found LIMIT {int(limit)}"  # noqa: S608 - only quoted internal table names and int(limit); values are bound params
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(sql, values)
        found.extend(found_id for (found_id,) in cursor.fetchall())
    return found


def referenced_keys(claim, keys, *, horizon=None):
    """The keys among ``keys`` that a cell other than the slot's own still
    references, in the claim's tenant (or any tenant if the claim has none).
    Such an object is never deleted: a duplicate, merge, clone or any other
    copy of the cell may show it. ``horizon`` defaults to the platform's
    hard-delete horizon: a cell soft-deleted before it does not count."""
    if horizon is None:
        with connection.cursor() as cursor:
            horizon = _soft_delete_horizon(_db_now(cursor))
    exclude = (claim.row_id, claim.column_id)
    return {
        key
        for key in dict.fromkeys(keys)
        if _cells_referencing(
            key,
            organization_id=claim.organization_id,
            exclude=exclude,
            horizon=horizon,
        )
    }


def remove_uncommitted_objects(claim_pk, lease):
    """Remove the objects of attempts that never recorded their put.

    Only keys under the slot's prefix are considered, and only those whose
    object is older than one lease plus ORPHAN_CLOCK_MARGIN, measured from the
    database clock against the object store's modification time. The recorded key, and the key of a live claim token, are never
    removed. Runs under the claim row lock so no put can be recorded
    meanwhile; a slot locked by a step in progress is skipped. Returns the
    number of objects removed.
    """
    client, bucket = _storage()
    with transaction.atomic():
        with connection.cursor() as cursor:
            _set_local(cursor, "lock_timeout", _milliseconds(_LOCK_WAIT))
            try:
                row = (
                    ImportImageSlotClaim.objects.select_for_update()
                    .filter(pk=claim_pk)
                    .first()
                )
            except OperationalError as error:
                if not _lock_not_available(error):
                    raise
                return 0
            if row is None:
                return 0
            cutoff = _db_now(cursor) - lease - ORPHAN_CLOCK_MARGIN
        kept = {row.stored_key}
        if row.claim_token is not None:
            kept.add(f"{row.object_prefix}{row.claim_token}")
        stale = [
            obj.object_name
            for obj in _keys_under(client, bucket, row)
            if obj.object_name not in kept
            and obj.last_modified is not None
            and obj.last_modified < cutoff
        ]
        referenced = referenced_keys(row, stale) if stale else set()
        removed = 0
        for key in stale:
            if key in referenced:
                continue
            client.remove_object(bucket, key)
            removed += 1
        return removed


def tidy_slot(dataset_id, row_id, column_id, slot, lease):
    """Best effort: remove a settled slot's uncommitted objects. Never raises
    and never logs an object key."""
    claim = None
    try:
        claim = ImportImageSlotClaim.objects.filter(
            dataset_id=dataset_id, row_id=row_id, column_id=column_id, slot=slot
        ).first()
        if claim is not None:
            remove_uncommitted_objects(claim.pk, lease)
    except Exception:  # noqa: BLE001
        logger.warning(
            "import_image_slot_tidy_failed", claim=str(getattr(claim, "pk", ""))
        )


class SlotPurgeIncomplete(Exception):
    """Some slot objects were not deleted. The claims are kept, so the
    sweeper deletes them later."""


def delete_slot_objects(claims):
    """Delete every object under each claim's slot prefix, committed or not,
    that no other cell of the slot's tenant references (referenced_keys).

    For every path that deletes a slot's cell: the recorded object and any
    uncommitted attempt's object are all the slot's data, unless a copy still
    shows them; a referenced object is kept and logged with reason
    ``referenced``. ``claims`` is a
    queryset of ImportImageSlotClaim. A prefix that cannot be enumerated or
    listed, or an object that cannot be removed, is logged with a reason
    word and passed over; every other prefix is still deleted. Raises
    SlotPurgeIncomplete at the end if anything was passed over, so the
    caller does not report the data as deleted. Returns the number of
    objects removed.
    """
    client, bucket = _storage()
    removed = 0
    reasons = []
    for claim in claims.only(
        "pk", "dataset_id", "row_id", "column_id", "organization_id", "object_prefix"
    ):
        pk = claim.pk
        try:
            keys = _keys_under(client, bucket, claim)
        except Exception:  # noqa: BLE001 - the next prefix is still deleted
            reasons.append("unlisted")
            logger.warning(
                "import_image_slot_purge_skipped", claim=str(pk), reason="unlisted"
            )
            continue
        if keys:
            try:
                referenced = referenced_keys(claim, [obj.object_name for obj in keys])
            except Exception:  # noqa: BLE001 - never delete what may be in use
                reasons.append("unchecked")
                logger.warning(
                    "import_image_slot_purge_skipped", claim=str(pk), reason="unchecked"
                )
                continue
            if referenced:
                # Another cell still shows these objects: they stay, and the
                # claim stays for the sweeper to look at again.
                logger.info(
                    "import_image_slot_purge_skipped",
                    claim=str(pk),
                    reason="referenced",
                )
                keys = [obj for obj in keys if obj.object_name not in referenced]
        for obj in keys:
            try:
                client.remove_object(bucket, obj.object_name)
                removed += 1
            except Exception:  # noqa: BLE001 - the next object is still deleted
                reasons.append("remove_failed")
                logger.warning(
                    "import_image_slot_purge_skipped",
                    claim=str(pk),
                    reason="remove_failed",
                )
    if reasons:
        raise SlotPurgeIncomplete(sorted(set(reasons)))
    return removed


# The sweeper. Every claim whose dataset, row or column no longer exists, or
# was soft-deleted longer ago than the platform's hard-delete horizon, has
# every key under its slot prefix deleted; the claim row goes only once a
# listing shows no key left and no put of any of its attempts can still land.
# Claims whose target exists, deleted or not within the horizon, are never
# touched, so a restore keeps its media.

# Claims locked and purged per transaction, and transactions per sweep run.
SWEEP_BATCH = 100
SWEEP_MAX_BATCHES = 50
# How long after the latest lease granted on a slot a put of one of its
# attempts may still land. A put can only start inside a live lease; the
# storage client gives each request 300 s socket timeouts and 6 tries
# (tfc/utils/storage_client.py, storage_http_client), so a stalled put ends
# within about an hour. Until this much later the claim row is kept, so a
# later sweep still finds and deletes a put that lands after a purge.
PUT_LANDING_BOUND = timedelta(days=1)


def _soft_delete_horizon(now):
    # The same horizon as the platform hard-delete, never a shorter one.
    try:
        from tfc.temporal.schedules import retention as _retention

        soft_delete_retention = getattr(
            _retention, "SOFT_DELETE_RETENTION", timedelta(days=30)
        )
    except ImportError:
        soft_delete_retention = timedelta(days=30)

    return now - soft_delete_retention


def _target_gone(horizon):
    """Claims whose dataset, row or column does not exist, or was
    soft-deleted before ``horizon``. A soft-deleted target with no deletion
    time is treated as deleted now: it is kept."""
    from django.db.models import Exists, OuterRef, Q

    from model_hub.models.develop_dataset import Column, Dataset, Row

    gone: Any = Q()
    for model, field in (
        (Dataset, "dataset_id"),
        (Row, "row_id"),
        (Column, "column_id"),
    ):
        # The plain manager: a target is gone only if no row exists at all,
        # whatever its workspace or deletion flag.
        target = model._base_manager.filter(pk=OuterRef(field))
        gone = gone | ~Exists(target)
        gone = gone | Exists(target.filter(deleted=True, deleted_at__lt=horizon))
    return gone


def _sweep_tenants(gone):
    return list(
        ImportImageSlotClaim.objects.filter(gone)
        .order_by("organization_id")
        .values_list("organization_id", flat=True)
        .distinct()
    )


def _target_still_gone(claim, horizon):
    """Recheck, under locks, that the claim's target is gone. Each existing
    dataset, row and column is locked FOR NO KEY UPDATE NOWAIT until the
    sweep's transaction ends: a restore (an UPDATE of ``deleted``) that
    committed before this sees the target live here, and one that comes
    later waits until the purge is done, as it would behind the platform's
    own hard delete. Returns None if gone, else the reason it is kept."""
    from model_hub.models.develop_dataset import Column, Dataset, Row

    quote = connection.ops.quote_name
    gone = False
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            for model, pk in (
                (Dataset, claim.dataset_id),
                (Row, claim.row_id),
                (Column, claim.column_id),
            ):
                cursor.execute(
                    f"SELECT deleted, deleted_at FROM {quote(model._meta.db_table)} "  # noqa: S608 - only quoted internal table names and int(limit); values are bound params
                    "WHERE id = %s FOR NO KEY UPDATE NOWAIT",
                    [pk],
                )
                found = cursor.fetchone()
                if found is None:
                    gone = True
                elif found[0] and found[1] is not None and found[1] < horizon:
                    gone = True
    except OperationalError as error:
        if not _lock_not_available(error):
            raise
        return "target_busy"
    return None if gone else "target_live"


def _purge_claim(client, bucket, claim, now):
    """Delete every key under one locked claim's prefix, then the claim row
    if no key is left and no put can still land. Returns (objects removed,
    claim removed, reason it was kept)."""
    removed = 0
    horizon = _soft_delete_horizon(now)
    reason = _target_still_gone(claim, horizon)
    if reason is not None:
        return removed, False, reason
    if claim.claim_token is not None:
        # The attempt still holding it finds its claim lost at its next step,
        # and its retry finds the target gone (acquire refuses it).
        claim.claim_token = None
        claim.lease_expires_at = None
        claim.save(update_fields=["claim_token", "lease_expires_at"])
    try:
        keys = _keys_under(client, bucket, claim)
    except Exception:  # noqa: BLE001 - kept for the next sweep
        return removed, False, "unlisted"
    referenced = set()
    if keys:
        try:
            referenced = referenced_keys(
                claim, [obj.object_name for obj in keys], horizon=horizon
            )
        except Exception:  # noqa: BLE001 - kept for the next sweep
            return removed, False, "claim_failed"
    failed = False
    for obj in keys:
        if obj.object_name in referenced:
            continue
        try:
            client.remove_object(bucket, obj.object_name)
            removed += 1
        except Exception:  # noqa: BLE001 - kept for the next sweep
            failed = True
    if failed:
        return removed, False, "remove_failed"
    if referenced:
        # A live copy still shows these objects; look again next run.
        return removed, False, "referenced"
    try:
        left = _keys_under(client, bucket, claim)
    except Exception:  # noqa: BLE001
        return removed, False, "unlisted"
    if left:
        return removed, False, "objects_left"
    granted = claim.lease_granted_until
    if granted is not None and granted + PUT_LANDING_BOUND > now:
        return removed, False, "put_may_land"
    ImportImageSlotClaim.objects.filter(
        pk=claim.pk, organization_id=claim.organization_id
    ).delete()
    return removed, True, None


# Reasons a claim is kept that mean the sweep failed and should be retried.
SWEEP_FAILURES = frozenset({"unlisted", "remove_failed", "claim_failed"})


def _rotation(now, items):
    """Start each hourly run at a different point, so claims or tenants that
    keep failing at the front cannot use up every run's batches."""
    if not items:
        return items
    start = int(now.timestamp() // 3600) % len(items)
    return items[start:] + items[:start]


def _pivot(now):
    # A claim id to start this run's walk of a tenant's claims from.
    hour = int(now.timestamp() // 3600)
    return uuid.uuid5(uuid.NAMESPACE_OID, f"import-image-slot-sweep:{hour}")


def sweep_orphaned_slots(*, now=None, batch_size=None, max_batches=None):
    """Delete the objects, then the claim rows, of image slots whose target
    is gone. Idempotent, and safe to run concurrently: each batch locks its
    claims with SKIP LOCKED, so a claim another sweep or a live attempt's
    step holds is left for the next run, and each claim's target is
    rechecked under lock before anything is deleted. Every claim query is
    scoped to one tenant. Each tenant gets at most ``max_batches`` batches
    of ``batch_size`` claims per run; tenants, and each tenant's claims, are
    walked from a point that moves every hour. ``now`` defaults to the
    database clock. Returns counts."""
    batch_size = batch_size or SWEEP_BATCH
    max_batches = max_batches or SWEEP_MAX_BATCHES
    client, bucket = _storage()
    if now is None:
        with connection.cursor() as cursor:
            now = _db_now(cursor)
    gone = _target_gone(_soft_delete_horizon(now))
    totals = {"claims": 0, "objects_removed": 0, "claims_removed": 0, "kept": {}}
    pivot = _pivot(now)
    for tenant in _rotation(now, _sweep_tenants(gone)):
        scope = (
            {"organization_id__isnull": True}
            if tenant is None
            else {"organization_id": tenant}
        )
        batches = 0
        # From the pivot to the end, then from the start up to the pivot.
        for window in ({"id__gte": pivot}, {"id__lt": pivot}):
            after = None
            while batches < max_batches:
                batch = _sweep_batch(
                    client, bucket, scope, window, gone, after, batch_size, now, totals
                )
                if not batch:
                    break
                batches += 1
                if len(batch) < batch_size:
                    break
                after = batch[-1].pk
        if batches >= max_batches:
            logger.warning(
                "import_image_slot_sweep_capped",
                tenant=str(tenant),
                batches=batches,
                reason="batch_limit",
            )
    return totals


def _sweep_batch(client, bucket, scope, window, gone, after, batch_size, now, totals):
    with transaction.atomic():
        claims = (
            ImportImageSlotClaim.objects.filter(**scope)
            .filter(**window)
            .filter(gone)
            .select_for_update(skip_locked=True, of=("self",))
            .order_by("id")
        )
        if after is not None:
            claims = claims.filter(id__gt=after)
        batch = list(claims[:batch_size])
        for claim in batch:
            totals["claims"] += 1
            try:
                with transaction.atomic():
                    removed, deleted, reason = _purge_claim(client, bucket, claim, now)
            except Exception:  # noqa: BLE001 - kept for the next sweep
                removed, deleted, reason = 0, False, "claim_failed"
            totals["objects_removed"] += removed
            totals["claims_removed"] += int(deleted)
            if reason is not None:
                totals["kept"][reason] = totals["kept"].get(reason, 0) + 1
                logger.info(
                    "import_image_slot_sweep_kept", claim=str(claim.pk), reason=reason
                )
    return batch


# Copies. A cell copied by duplicate rows, duplicate dataset or merge gets
# its own copy of every committed slot object of the same tenant that its
# value references: a server-side copy within the upload bucket into a new
# slot of the new cell, recorded by a new claim, so the copy no longer
# depends on the source slot's lifecycle. The adoption command does the same
# for cells that already share a slot's object.

# Keys the slot helpers write: images/<dataset uuid>/<slot uuid>/<token uuid>.
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_SLOT_KEY = re.compile(rf"images/{_UUID}/{_UUID}/{_UUID}")
# Claims looked up, and objects copied, per step.
COPY_BATCH = 100


class SlotCopyFailed(Exception):
    """An object a new cell references could not be copied into its own
    slot. Nothing that references the copy may be kept."""


def _slot_keys(value):
    return list(dict.fromkeys(_SLOT_KEY.findall(value))) if value else []


def _new_slot(dataset_id):
    prefix = f"images/{dataset_id}/{uuid.uuid4()}/"
    return prefix, f"{prefix}{uuid.uuid4()}"


def _copy_object(client, bucket, source_key, target_key):
    from minio.commonconfig import CopySource

    client.copy_object(bucket, target_key, CopySource(bucket, source_key))


def remove_copied_objects(keys):
    """Best effort: remove objects copied for cells that were not kept."""
    if not keys:
        return
    client, bucket = _storage()
    for key in list(keys):
        try:
            client.remove_object(bucket, key)
        except Exception:  # noqa: BLE001 - left as an unclaimed object
            logger.warning("import_image_slot_copy_cleanup_failed")
    del keys[:]


def copy_slot_objects(cells, organization_id, copied):
    """Give each new cell its own copy of the slot objects it references.

    ``cells`` are unsaved Cell instances with id, dataset_id, row_id,
    column_id and value set, all in datasets of ``organization_id``. For
    every key in a value that is the committed object (``stored_key``) of a
    claim of the same tenant, the object is copied server-side into a new
    slot ``images/<cell's dataset>/<uuid>/`` and the value is rewritten to
    it. Returns the unsaved claims to insert with the cells. Every copied
    key is appended to ``copied`` first, so the caller can remove them if
    the cells are not kept (remove_copied_objects). Raises SlotCopyFailed
    on any failure, after removing what it copied.
    """
    wanted = [(cell, _slot_keys(cell.value)) for cell in cells]
    keys = list(dict.fromkeys(key for _cell, found in wanted for key in found))
    if not keys:
        return []
    owned: set[str] = set()
    for start in range(0, len(keys), COPY_BATCH):
        owned.update(
            stored_key
            for stored_key in ImportImageSlotClaim.objects.filter(
                organization_id=organization_id,
                stored_key__in=keys[start : start + COPY_BATCH],
            ).values_list("stored_key", flat=True)
            if stored_key is not None
        )
    if not owned:
        return []
    client, bucket = _storage()
    from tfc.utils.storage_client import get_object_url

    with connection.cursor() as cursor:
        now = _db_now(cursor)
    claims = []
    # Two copied cells can land on one target row and column (a merge maps
    # same-named columns onto one); each copy takes the next slot there.
    next_slot: dict[Any, int] = {}
    try:
        for cell, found in wanted:
            target_cell = (cell.dataset_id, cell.row_id, cell.column_id)
            for key in found:
                if key not in owned:
                    continue
                slot = next_slot.get(target_cell, 0)
                next_slot[target_cell] = slot + 1
                prefix, target = _new_slot(cell.dataset_id)
                copied.append(target)
                _copy_object(client, bucket, key, target)
                cell.value = cell.value.replace(key, target)
                claims.append(
                    ImportImageSlotClaim(
                        dataset_id=cell.dataset_id,
                        row_id=cell.row_id,
                        column_id=cell.column_id,
                        slot=slot,
                        event_id=uuid.uuid4(),
                        object_prefix=prefix,
                        stored_key=target,
                        image_url=get_object_url(bucket, target),
                        cell_id=cell.id,
                        organization_id=organization_id,
                        lease_granted_until=now,
                    )
                )
    except Exception as error:
        remove_copied_objects(copied)
        raise SlotCopyFailed() from error
    return claims


def adopt_shared_references(
    *,
    organization_id=None,
    batch_size=COPY_BATCH,
    max_batches=None,
    dry_run=False,
    after=None,
):
    """Move every cell that shares another slot's committed object onto its
    own copy. Walks claims with a committed object by (tenant, id) in
    batches; for each one, the cells of the same tenant other than the
    slot's own that reference its object are adopted one at a time, each in
    its own transaction: the cell is locked (NOWAIT; a busy cell is left for
    the next run), rechecked, its object copied server-side into a new slot
    of the cell, the claim inserted and the value rewritten. Never deletes
    or changes a source object, claim or cell. Idempotent: an adopted cell
    no longer references the source.

    ``after`` is an (organization id, claim id) cursor to resume from; a run
    stopped by ``max_batches`` returns the cursor to pass next as ``next``
    (None once the walk is complete). Claims with no tenant are never
    adopted (their tenant cannot be trusted); they are counted, with the
    cells that reference them in any tenant, as ``no_tenant_claims`` and
    ``no_tenant_references``, and stay protected by the delete guard.
    Returns counts."""
    totals: dict[str, Any] = {
        "claims": 0,
        "references": 0,
        "adopted": 0,
        "busy": 0,
        "failed": 0,
        "no_tenant_claims": 0,
        "no_tenant_references": 0,
        "next": None,
    }
    if organization_id is None and after is None:
        for claim in ImportImageSlotClaim.objects.filter(
            stored_key__isnull=False, organization_id__isnull=True
        ).iterator():
            totals["no_tenant_claims"] += 1
            totals["no_tenant_references"] += len(
                _cells_referencing(
                    claim.stored_key,
                    organization_id=None,
                    exclude=(claim.row_id, claim.column_id),
                    limit=None,
                )
            )
    claims = ImportImageSlotClaim.objects.filter(
        stored_key__isnull=False, organization_id__isnull=False
    )
    if organization_id is not None:
        claims = claims.filter(organization_id=organization_id)
    batches = 0
    while max_batches is None or batches < max_batches:
        page = claims.order_by("organization_id", "id")
        if after is not None:
            page = page.filter(
                Q(organization_id__gt=after[0])
                | Q(organization_id=after[0], id__gt=after[1])
            )
        batch = list(page[:batch_size])
        if not batch:
            break
        batches += 1
        after = (batch[-1].organization_id, batch[-1].pk)
        for claim in batch:
            totals["claims"] += 1
            holders = _cells_referencing(
                claim.stored_key,
                organization_id=claim.organization_id,
                exclude=(claim.row_id, claim.column_id),
                limit=None,
            )
            totals["references"] += len(holders)
            if dry_run:
                continue
            for cell_id in holders:
                outcome = _adopt(claim, cell_id)
                totals[outcome] = totals.get(outcome, 0) + 1
        if len(batch) < batch_size:
            after = None
            break
    else:
        # Stopped by max_batches: there may be more to walk.
        totals["next"] = after
    return totals


def _adopt(claim, cell_id):
    from model_hub.models.develop_dataset import Cell, Dataset, Row

    quote = connection.ops.quote_name
    client, bucket = _storage()
    copied = []
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            _set_local(cursor, "lock_timeout", _milliseconds(_LOCK_WAIT))
            try:
                cursor.execute(
                    f"SELECT c.value, c.column_id, r.id, r.dataset_id, d.organization_id "  # noqa: S608 - only quoted internal table names and int(limit); values are bound params
                    f"FROM {quote(Cell._meta.db_table)} c "
                    f"JOIN {quote(Row._meta.db_table)} r ON r.id = c.row_id "
                    f"JOIN {quote(Dataset._meta.db_table)} d ON d.id = r.dataset_id "
                    "WHERE c.id = %s FOR UPDATE OF c NOWAIT",
                    [cell_id],
                )
            except OperationalError as error:
                if not _lock_not_available(error):
                    raise
                return "busy"
            found = cursor.fetchone()
            if found is None:
                return "gone"
            value, column_id, row_id, dataset_id, tenant = found
            key = claim.stored_key
            if not value or key not in value:
                return "gone"
            if tenant != claim.organization_id:
                return "other_tenant"
            cursor.execute(
                f"SELECT COALESCE(MAX(slot) + 1, 0) FROM "  # noqa: S608 - only quoted internal table names and int(limit); values are bound params
                f"{quote(ImportImageSlotClaim._meta.db_table)} "
                "WHERE dataset_id = %s AND row_id = %s AND column_id = %s",
                [dataset_id, row_id, column_id],
            )
            slot = cursor.fetchone()[0]
            prefix, target = _new_slot(dataset_id)
            copied.append(target)
            _copy_object(client, bucket, key, target)
            from tfc.utils.storage_client import get_object_url

            ImportImageSlotClaim.objects.create(
                dataset_id=dataset_id,
                row_id=row_id,
                column_id=column_id,
                slot=slot,
                event_id=uuid.uuid4(),
                object_prefix=prefix,
                stored_key=target,
                image_url=get_object_url(bucket, target),
                cell_id=cell_id,
                organization_id=tenant,
                lease_granted_until=_db_now(cursor),
            )
            cursor.execute(
                f"UPDATE {quote(Cell._meta.db_table)} SET value = %s WHERE id = %s",  # noqa: S608 - only quoted internal table names and int(limit); values are bound params
                [value.replace(key, target), cell_id],
            )
    except Exception:  # noqa: BLE001 - this cell is left as it was
        remove_copied_objects(copied)
        logger.warning(
            "import_image_slot_adopt_failed", claim=str(claim.pk), cell=str(cell_id)
        )
        return "failed"
    return "adopted"
