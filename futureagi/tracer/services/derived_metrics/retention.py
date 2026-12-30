"""Source retention of the live metric store: checkpoints first, then deletion.

Retention is based on unit_start. Expired statistics and identifying group labels
are discarded, never converted into indefinitely surviving history. Frozen
results use the same source policy (source_retention.py).

An expiry publishes a checkpoint without the expired rows (compaction.HeadCopy),
which revokes every older generation in the same transaction, and only then
deletes. TrajectDB has no partition to drop: the rows of the revoked generations
are deleted by predicate, which rewrites the table without them, and read back to
prove none is left. The scheduled cleanup (history_gc.py) merges what remains.

Purge planning uses the same short serialization as publication/pin capture;
deletes address immutable, generation-bounded namespaces and wait for write
receipts. Audit hashes are never rewritten; terminal private replay/preimage
chunks can be deleted whole.
"""

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Any
from uuid import UUID

from django.db import connection
from django.db.models import Q
from django.utils import timezone

from tracer.models.derived_metric import (
    DerivedMetricVersion,
    MetricAttemptLedgerChunk,
    MetricErasureRequest,
    MetricGenerationPin,
    MetricProjectRefresh,
    MetricReadManifest,
    MetricRefreshAttempt,
    MetricStateConflict,
)
from tracer.services.derived_metrics.bounded_reads import (
    committed_pages,
)
from tracer.services.derived_metrics.compaction import QUARTER, HeadCopy
from tracer.services.derived_metrics.deletion_protocol import (
    _intent,
    revoke_generations,
    serialized_project,
)
from tracer.services.derived_metrics.publication import pinned_read
from tracer.services.derived_metrics.sources import span_identity
from tracer.services.derived_metrics.storage import (
    BUCKET_CHECKPOINT,
    BUCKET_TOTALS,
    FIELD_CHECKPOINT,
    FIELD_VALUES,
    NIL_ID,
    RETIRED_PARTS,
    SOURCE_DEPENDENCIES,
    TABLES,
    MetricTable,
    utc,
)

DEFAULT_EXPIRY_INTERVAL_SECONDS = 86_400
_CURRENT_HEAD = object()


# -- the cutoff ---------------------------------------------------------------


def retention_cutoff(days, *, now=None):
    if type(days) is not int:
        raise ValueError("retention days must be an integer")
    return (
        None
        if days <= 0
        else (now or timezone.now()).astimezone(UTC) - timedelta(days=days)
    )


def expiry_interval():
    """Batch scheduling cadence, NOT a physical-deletion completion SLA.

    Reads enforce the exact cutoff. Failed/outstanding cleanup remains durable
    and incomplete until its write barrier and final scrub have been verified.
    """
    from django.conf import settings
    from django.core.exceptions import ImproperlyConfigured

    value = getattr(
        settings, "METRICS_EXPIRY_INTERVAL_SECONDS", DEFAULT_EXPIRY_INTERVAL_SECONDS
    )
    if type(value) is not int or not 60 <= value <= 604_800:
        raise ImproperlyConfigured(
            "METRICS_EXPIRY_INTERVAL_SECONDS must be an integer from 60 to 604800"
        )
    return timedelta(seconds=value)


def physical_cutoff(writer, *, now, head=_CURRENT_HEAD, ceilings=None):
    """The cutoff writers enforce physically: batched once per expiry interval.

    Within one interval of the last logical expiry (retention_floor_set_at on
    the head) it holds that expiry's floor, so a continuous cutoff does not
    rewrite the whole head on nearly every pass. After the interval it is the
    exact cutoff again, and the next pass retires everything past it. Reads
    keep the exact cutoff, so no reader sees evidence past the policy.
    """
    days = writer.retention_days() if writer.retention_days is not None else 0
    exact = retention_cutoff(days, now=now)
    if exact is None:
        return None
    if ceilings is None:
        if head is _CURRENT_HEAD:
            head = MetricProjectRefresh.for_project(
                writer.lease.project_id
            ).head_manifest
        ceilings = head.published_by.source_ceilings if head is not None else {}
    floor, stamped, stamped_days = (
        ceilings.get("retention_floor"),
        ceilings.get("retention_floor_set_at"),
        ceilings.get("retention_floor_days"),
    )
    # A shortened policy is a retention CHANGE, not the cutoff moving: it
    # applies at once, never batched.
    if (
        floor
        and stamped
        and type(stamped_days) is int
        and days >= stamped_days
        and now - datetime.fromisoformat(str(stamped)) < expiry_interval()
    ):
        return min(exact, datetime.fromisoformat(str(floor)))
    return exact


def head_cutoff(writer, head):
    """The physical cutoff of a head, never below the floor it already enforced.

    A longer policy cannot restore values an earlier expiry retired, so the
    floor of the last expiry stays a lower bound for good.
    """
    cutoff = physical_cutoff(writer, now=writer.lease.clock(), head=head)
    floor = (
        head.published_by.source_ceilings.get("retention_floor")
        if head is not None
        else None
    )
    if not floor:
        return cutoff
    floor = utc(datetime.fromisoformat(str(floor)))
    return floor if cutoff is None else max(cutoff, floor)


def _stored_before(writer, attempts, cutoff) -> bool:
    """Whether these attempts still store a row dated before the cutoff.

    Every revision counts, not only winners: a superseded old row is evidence
    past the policy too. Lifecycle rows have no start of their own; they leave
    with their unit.
    """
    attempts = tuple(str(attempt) for attempt in attempts)
    if not attempts:
        return False
    params = {
        "old_org": str(writer.org_id),
        "old_project": str(writer.lease.project_id),
        "old_attempts": attempts,
        "old_start": utc(cutoff),
        # A bucket goes once its last instant is past the cutoff.
        "old_bucket": utc(cutoff) - QUARTER,
    }
    scope = (
        "org_id = %(old_org)s AND project_id = %(old_project)s "
        "AND attempt_id IN %(old_attempts)s AND "
    )
    return any(
        writer.store.exists(table, scope + "unit_start < %(old_start)s", params)
        for table in (FIELD_VALUES, FIELD_CHECKPOINT, SOURCE_DEPENDENCIES)
    ) or any(
        writer.store.exists(table, scope + "bucket_start <= %(old_bucket)s", params)
        for table in (BUCKET_TOTALS, BUCKET_CHECKPOINT, RETIRED_PARTS)
    )


def holds_rows_before(writer, head, cutoff) -> bool:
    return _stored_before(writer, (a for _, a in head.allowed_attempts()), cutoff)


def _expired_physical_payload(writer, head, cutoff) -> bool:
    """The same for attempts the head does NOT reach.

    Compaction must not hide an all-revisions privacy deadline. Rows of attempts
    that Postgres no longer knows are reaped by RefreshWriter.scrub_orphans.
    """
    reachable = {a for _, a in head.allowed_attempts()}
    others = (
        MetricRefreshAttempt.objects.filter(project_id=writer.lease.project_id)
        .exclude(id__in=reachable)
        .values_list("id", flat=True)
    )
    return _stored_before(writer, others, cutoff)


# -- reads of single units ----------------------------------------------------


def expired_cell(row: Mapping[str, Any]) -> dict[str, Any]:
    """An expired unit as a reader may show it: its id and that it expired."""
    return {
        **row,
        **dict.fromkeys(
            (
                "value_bool",
                "value_number",
                "value_text",
                "part_n",
                "part_d",
                "sample_probability",
                "population_size",
                "settled_at",
            )
        ),
        **{name: {} for name in ("inputs", "inputs_bool", "inputs_text")},
        **dict.fromkeys(
            (
                "session_id",
                "user_id",
                "group_key",
                "sampling_scope",
                "sampling_stratum",
                "sampling_design",
            ),
            "",
        ),
        "last_arrival_ns": 0,
        "status": "no_value",
        "no_value_reason": "retention_expired",
    }


def read_field_cells(
    store, scope, pin, field_id, field_version, unit_ids, *, retention_days, now=None
):
    """Current cells of explicit units, with expired evidence removed.

    retention_days is a callable, deliberately not a pin-time cached horizon.
    A queued snapshot must call assert_capture_retained in its locked capture
    path, rather than interpreting these explicit expired cells as an empty result.
    """
    from tracer.services.derived_metrics.unit_reads import committed_unit_values

    with pinned_read(store, scope.project, pin=pin, now=now) as (manifest, _):
        cells = committed_unit_values(
            store,
            scope,
            field_id,
            field_version,
            unit_ids,
            manifest,
            include_deleted=False,
        )
        # Asked after the read: a policy change while the store was answering
        # cannot deliver evidence it has just expired.
        cutoff = retention_cutoff(retention_days(), now=now)
        return [
            expired_cell(cell)
            if cutoff is not None and cell["unit_start"] < cutoff
            else cell
            for cell in cells
        ]


def assert_capture_retained(pin, unit_starts, *, retention_days, now=None):
    cutoff = retention_cutoff(retention_days(), now=now)
    if not pin.is_usable(now) or (cutoff and any(s < cutoff for s in unit_starts)):
        raise MetricStateConflict("retention_expired")


# -- private payloads in Postgres ---------------------------------------------


def _terminal_payloads(project_id, *, recovery_attempt=None, through_generation=None):
    # Committed output bytes are unnecessary, but the newest retention checkpoint
    # may be the ONLY durable nomination of unconsumed, retained failed work.
    # Preserve just that handoff, not its frozen output or predecessor revisions.
    chunks = MetricAttemptLedgerChunk.objects.filter(
        attempt__project_id=project_id,
        attempt__state__in=["committed", "aborted"],
    )
    if through_generation is not None:
        chunks = chunks.filter(attempt__generation__lte=through_generation)
    if recovery_attempt is not None:
        chunks = chunks.exclude(Q(attempt=recovery_attempt) & ~Q(part="cleanup_intent"))
    return chunks


def _purge_terminal_payloads(
    project_id, *, recovery_attempt=None, through_generation=None
):
    # Private repair keysets were once duplicated outside the purgeable ledger.
    # Privacy cleanup cannot wait for those audit rows' history TTL.
    MetricRefreshAttempt.scrub_private_cursor_metadata(project_id)
    from tracer.models.derived_metric import MetricCompactionRange

    ranges = MetricCompactionRange.objects.filter(
        attempt__project_id=project_id, attempt__state__in=["committed", "aborted"]
    )
    if through_generation is not None:
        ranges = ranges.filter(attempt__generation__lte=through_generation)
    # Bounds can identify erased subjects. The independent nonidentifying
    # submission outbox survives this deletion and still fences late writes.
    removed = ranges.delete()[0]
    return (
        removed
        + _terminal_payloads(
            project_id,
            recovery_attempt=recovery_attempt,
            through_generation=through_generation,
        ).delete()[0]
    )


def _recovery_attempt(head):
    """The attempt whose ledger holds work nobody has consumed yet."""
    pending = head.published_by.source_ceilings.get("recovery_pending")
    return head.published_by if pending else None


def _verified_delete(store, table, predicate, params):
    store.delete(table, predicate, params)
    if store.exists(table, predicate, params):
        raise MetricStateConflict("physical scrub is incomplete")


def _close_failed_attempts(function):
    """Leave no PREPARED attempt behind when ``function`` fails."""

    @wraps(function)
    def guarded(writer, *args, **kwargs):
        open_attempts = MetricRefreshAttempt.objects.filter(
            project_id=writer.lease.project_id,
            state__in=MetricRefreshAttempt.OPEN_STATES,
        )
        prior = set(open_attempts.values_list("id", flat=True))
        try:
            return function(writer, *args, **kwargs)
        except Exception:
            from tracer.services.derived_metrics.refresh import PASS_YIELD

            # The next fenced writer carries this ledger, but no failed PREPARED
            # attempt remains eligible for publication or pins private state.
            for attempt_id in (
                open_attempts.filter(fencing_epoch=writer.lease.grant.fencing_epoch)
                .exclude(id__in=prior)
                .values_list("id", flat=True)
            ):
                MetricRefreshAttempt.abort(
                    attempt_id, reason=PASS_YIELD, **writer.lease.check()
                )
            raise

    return guarded


# -- expiry -------------------------------------------------------------------


class _PolicyWriter:
    """A writer seen through an explicit retention policy (expire_project)."""

    def __init__(self, writer, retention_days):
        self.lease, self.retention_days = writer.lease, retention_days


def _pending(project_id, *protocols):
    return MetricErasureRequest.objects.filter(
        project_key=project_id, store_payload__protocol__in=protocols
    ).exclude(status="done")


def _floor_ceilings(writer, head, cutoff, days):
    """The retention floor and the admission terms that follow from it.

    retention_retired_live: whether any purge so far retired live published
    unit evidence. Only then can a unit without anchor proof be retired
    evidence reappearing, so only then does admission require proof.

    retention_floor_at: a span that arrived after it cannot be evidence a purge
    retired. A purge retires only what its head captured, so this is that head's
    capture high-water less discovery's late-arrival OVERLAP. None when the
    high-water is unknown: then nothing is exempt.
    """
    from tracer.services.derived_metrics.changes import OVERLAP
    from tracer.services.derived_metrics.refresh import captured_through

    inherited = head.published_by.source_ceilings
    ceilings = {
        "retention_floor": cutoff,
        "retention_floor_set_at": writer.lease.clock().isoformat(),
        "retention_floor_days": days,
    }
    retires_live = any(
        committed_pages(
            writer.store,
            FIELD_VALUES,
            head,
            org_id=writer.org_id,
            project_id=writer.lease.project_id,
            columns=("unit_id",),
            where="row_deleted = 0 AND unit_start < %(live_expiry_cutoff)s",
            params={"live_expiry_cutoff": utc(cutoff)},
            page_rows=1,
        )
    )
    if not retires_live:
        ceilings["retention_retired_live"] = bool(
            inherited.get(
                "retention_retired_live", bool(inherited.get("retention_floor"))
            )
        )
        ceilings["retention_floor_at"] = inherited.get("retention_floor_at")
        return ceilings
    captured = captured_through(inherited)
    ceilings["retention_retired_live"] = True
    ceilings["retention_floor_at"] = (
        None if captured is None else (captured - OVERLAP).isoformat()
    )
    return ceilings


def _retained_handoff(copy: HeadCopy, recovery: Mapping[str, list]):
    """``(ledger, dropped)``: failed work that is provably inside retention.

    An entry stays when it is dated after the cutoff and its conversation, if it
    names one, has a committed start after it. Anything else is dropped rather
    than kept past the policy: the pass that held it consumed no cursor, so its
    arrivals are discovered again, and ``dropped`` asks for a repair sweep, which
    also visits committed rows whose source is gone.
    """

    def owner(entry):
        return entry.get("canonical_session_id") or (
            entry.get("unit_id") if entry.get("level") != "span" else ""
        )

    def dated(entry):
        if entry.get("unit_start"):
            return utc(datetime.fromisoformat(str(entry["unit_start"]))) >= copy.cutoff
        if entry.get("bucket_start"):
            return copy.live_quarter(
                utc(datetime.fromisoformat(str(entry["bucket_start"])))
            )
        return False

    entries = [entry for values in recovery.values() for entry in values]
    owners = {str(owner(entry)) for entry in entries if owner(entry)}
    proven = copy.committed_units(owners) - copy.expired_units(owners)
    kept: dict[str, list] = {}
    dropped = False
    for part, values in recovery.items():
        kept[part] = [
            entry
            for entry in values
            if dated(entry) and (not owner(entry) or str(owner(entry)) in proven)
        ]
        dropped = dropped or len(kept[part]) < len(values)
    return kept, dropped


def _finish_unlimited_replan(writer, head, retention_days):
    """Revalidate obsolete policy debt without claiming an erase or consuming work.

    No permanent floor may be removed here. The failed attempts and submission
    receipts stay durable for ordinary repair/drainage; this receipt establishes
    only that the current unlimited policy no longer requires their expiry.
    """
    from django.apps import apps

    project_id = writer.lease.project_id
    if head is None or not _pending(project_id, "metric_policy_replan").exists():
        return False
    writer.store.assert_visible(head)
    with serialized_project(project_id):
        writer.lease.check()
        current = MetricProjectRefresh.for_project(project_id).head_manifest
        if (
            current is None
            or current.id != head.id
            or current.revoked_at is not None
            or current.published_by.source_ceilings.get("retention_floor")
        ):
            raise MetricStateConflict("policy replan base changed or expired")
        apps.get_model("accounts", "Organization")._base_manager.select_for_update(
            no_key=True
        ).get(id=writer.org_id)
        if retention_cutoff(retention_days(), now=writer.lease.clock()) is not None:
            raise MetricStateConflict("policy changed during unlimited revalidation")
        debts = _pending(project_id, "metric_policy_replan").filter(
            organization_key=writer.org_id
        )
        selected = list(
            debts.order_by("requested_at", "id").values_list("id", "deletion_key")[:100]
        )
        if not selected:
            return False
        attempts = []
        for _, key in selected:
            if key is None or not key.startswith("retention-replan:"):
                raise MetricStateConflict("policy replan attempt is not proven")
            try:
                attempts.append(UUID(key.split(":", 1)[1]))
            except ValueError:
                raise MetricStateConflict(
                    "policy replan attempt is not proven"
                ) from None
        # Only the actual aborted proposals qualify. Never turn missing history
        # or an unknown still-running sender into a completion receipt.
        if MetricRefreshAttempt.objects.filter(
            project_id=project_id, id__in=attempts, state="aborted"
        ).count() != len(set(attempts)):
            raise MetricStateConflict("policy replan attempts are not fenced")
        debts.filter(id__in=[key for key, _ in selected]).update(
            status="done",
            completed_at=writer.lease.clock(),
            receipts={
                "policy_revalidated": {"unlimited": True, "erasure_performed": False}
            },
        )
        MetricProjectRefresh.objects.filter(project_id=project_id).update(
            pending_repair=True,
            pending_expiry=_pending(
                project_id, "metric_expiry", "metric_policy_replan"
            ).exists(),
        )
    return True


@_close_failed_attempts
def expire_project(writer, definitions=(), *, retention_days, now=None):
    """Publish a checkpoint without the expired rows, revoke, then purge.

    ``definitions`` are recorded with the checkpoint. A failed physical purge
    leaves safe reads (the old pins are revoked) and is idempotently retried; it
    must not be reported as a completed physical erase. All old physical
    revisions are deleted, not merely the current allowlist.
    """
    if connection.in_atomic_block:
        raise MetricStateConflict("physical purge requires an outer commit boundary")
    now = now or writer.lease.clock()
    # Read once: the cutoff, the floor and the attempt must state one policy, so
    # that publication refuses this checkpoint if a shorter one is set meanwhile.
    days = retention_days()
    unlimited = retention_cutoff(days, now=now) is None
    project_id = writer.lease.project_id
    head = MetricProjectRefresh.for_project(project_id).head_manifest
    cutoff = head_cutoff(_PolicyWriter(writer, lambda: days), head)
    if cutoff is None:
        revalidated = _finish_unlimited_replan(writer, head, retention_days)
        return {"unlimited": unlimited, "purged": False, "revalidated": revalidated}
    with serialized_project(project_id):
        writer.lease.check()
        from tracer.services.derived_metrics.backfill import scrub_expired_progress

        scrub_expired_progress(project_id, cutoff=cutoff, now=now)
        head = MetricProjectRefresh.for_project(project_id).head_manifest
        if head is None:
            return {"unlimited": unlimited, "purged": False}
        if head.revoked_at:
            raise MetricStateConflict("expired base requires source rebuild")
        # Classification below reads the store without a transaction. Keep
        # predecessors open (and therefore GC-rooted) until their complete,
        # policy-safe handoff is durable in the successor.
        predecessors = list(
            MetricRefreshAttempt.objects.filter(
                project_id=project_id,
                state__in=MetricRefreshAttempt.OPEN_STATES,
                fencing_epoch__lte=writer.lease.grant.fencing_epoch,
            ).values_list("id", flat=True)
        )
        recovery = writer.abort_stale(abort=False)
    writer.store.assert_visible(head)
    if (
        not any(recovery.values())
        and not _pending(project_id, "metric_policy_replan").exists()
        and not holds_rows_before(writer, head, cutoff)
        and not _expired_physical_payload(writer, head, cutoff)
    ):
        pending = _pending(project_id, "metric_expiry").exists()
        return {
            "unlimited": unlimited,
            "purged": finish_pending_expiry(writer) if pending else False,
        }
    copy = HeadCopy(writer, head, cutoff=cutoff)
    handoff, dropped = _retained_handoff(copy, recovery)
    recovery_pending = any(handoff.values())
    floor_terms = _floor_ceilings(writer, head, cutoff, days)
    with serialized_project(project_id):
        # Classification ran without the lifecycle lock. Revocation need not
        # change the head id or lease, so check the copied base again.
        current = MetricProjectRefresh.for_project(project_id).head_manifest
        if current is None or current.id != head.id or current.revoked_at is not None:
            raise MetricStateConflict("retention base changed or expired")
        # Register the successor under the same lock as these fresh checks:
        # subsequent revocations must abort it before any copy can publish.
        attempt = writer.begin(
            purpose="compaction",
            ceilings={
                "retention_cutoff": cutoff,
                "retention_days": days,
                **floor_terms,
                "recovery_pending": recovery_pending,
                # Expired handoffs are discharged without retaining their ids
                # or advancing discovery.
                "consumes_recovery": str(head.id)
                if _recovery_attempt(head) and not recovery_pending
                else None,
                "logical_expiry": True,
            },
            versions=[
                {
                    "id": getattr(d, "id", None),
                    "metric_id": d.metric_id,
                    "version": d.version,
                    "level": d.level,
                }
                for d in definitions
            ],
            ledger=handoff,
        )
        # No store work inside this short atomic handoff. An interrupted append
        # rolls it all back, leaving every predecessor and its ledger available
        # to the next fenced writer.
        for predecessor in predecessors:
            MetricRefreshAttempt.abort(
                predecessor, reason="retention_replan", **writer.lease.check()
            )
        # Yielded passes' ledgers are in this checkpoint's handoff too.
        writer.mark_yields_carried()
        if dropped:
            MetricProjectRefresh.objects.filter(project_id=project_id).update(
                pending_repair=True
            )
    copy.freeze(attempt)
    writer.seal(attempt, cursors={"pending_expiry": False})
    manifest = writer.stage_and_publish(attempt)
    # Revocations and cleanup intent are ALREADY committed with this manifest.
    # Never roll PG back to evidence removed by a physical delete.
    complete = purge_checkpoint(writer)
    return {"unlimited": unlimited, "purged": complete, "manifest": str(manifest.id)}


# -- physical deletion --------------------------------------------------------


def purge_checkpoint(writer):
    """Retry cleanup from a logically safe head; revocation happened at publish."""
    if connection.in_atomic_block:
        raise MetricStateConflict("physical purge requires an outer commit boundary")
    with serialized_project(writer.lease.project_id):
        writer.lease.check()
        head = _safe_head(writer.lease.project_id)
        _purge_terminal_payloads(
            writer.lease.project_id,
            recovery_attempt=_recovery_attempt(head),
            through_generation=head.generation,
        )
    return finish_pending_expiry(writer)


def _safe_head(project_id):
    head = MetricProjectRefresh.for_project(project_id).head_manifest
    if head is None or head.revoked_at:
        raise MetricStateConflict("retention cleanup requires a safe checkpoint")
    return head


def _kept_attempts(writer, head) -> tuple[str, ...]:
    """Attempts whose rows a reader may still reach.

    Publication-time revocation removed every affected old pin. Safe
    POST-expiry states that a later compaction superseded stay while a request
    or snapshot holds them; scrubbing only against the head would turn a valid
    retained capture into an empty result.
    """
    project_id, now = writer.lease.project_id, writer.lease.clock()
    roots = set(
        MetricGenerationPin.objects.filter(
            project_id=project_id,
            invalidated_at__isnull=True,
            expires_at__gt=now,
            manifest__revoked_at__isnull=True,
            definition_version__pins_revoked_at__isnull=True,
        ).values_list("manifest_id", flat=True)
    )
    roots.update(
        MetricRefreshAttempt.objects.filter(
            project_id=project_id,
            state__in=MetricRefreshAttempt.OPEN_STATES,
            expires_at__gt=now,
            parent_manifest__revoked_at__isnull=True,
        )
        .exclude(parent_manifest_id=None)
        .values_list("parent_manifest_id", flat=True)
    )
    kept = {str(a) for _, a in head.allowed_attempts()}
    for retained in MetricReadManifest.objects.filter(id__in=roots):
        kept.update(str(a) for _, a in retained.allowed_attempts())
    return tuple(sorted(kept)) or (NIL_ID,)


def _drained(submissions) -> bool:
    """Whether every registered write has its synchronous response."""
    done = submissions.filter(
        status="done", receipts__synchronous_response__drained=1
    )
    return submissions.count() == done.count()


def finish_pending_expiry(writer, *, expiry_id=None):
    """Drain obligations independently of ledger/manifest GC and horizon changes.

    A successful early DELETE is NOT a completion receipt. Unknown submission
    outcomes remain pending, even after a timeout, lost lease or server restart.
    Once every submission has a synchronous response, a SECOND verified scrub is
    mandatory. A crash before its durable receipt safely repeats that scrub.
    """
    project_id = writer.lease.project_id
    pending = _pending(project_id, "metric_expiry")
    if expiry_id is not None:
        if connection.in_atomic_block:
            raise MetricStateConflict(
                "physical purge requires an outer commit boundary"
            )
        pending = pending.filter(
            id=expiry_id,
            organization_key=writer.org_id,
            scope_kind="history",
            status__in=("queued", "failed"),
            completed_at__isnull=True,
        )
    with serialized_project(project_id):
        writer.lease.check()
        head = _safe_head(project_id)
        if expiry_id is not None:
            state = MetricProjectRefresh.objects.get(project_id=project_id)
            intent = pending.first()
            through = intent.store_payload.get("through_generation") if intent else None
            if (
                intent is None
                or type(through) is not int
                or not 0 <= through <= state.generation_high_water
                or intent.deletion_key
                != f"expiry:{intent.store_payload.get('checkpoint_attempt')}"
            ):
                raise MetricStateConflict(
                    "cleanup requires a durable expiry obligation"
                )
        boundaries = [
            payload["through_generation"]
            for payload in pending.values_list("store_payload", flat=True)
        ]
        private_cleanup = head.published_by.source_ceilings.get(
            "private_cleanup_through"
        )
        if private_cleanup is not None:
            boundaries.append(private_cleanup)
        if boundaries:
            # Commit PG privacy cleanup independently of fallible store deletes.
            _purge_terminal_payloads(
                project_id,
                recovery_attempt=_recovery_attempt(head),
                through_generation=max(boundaries),
            )
    with serialized_project(project_id):
        writer.lease.check()
        head = _safe_head(project_id)
        keep = _kept_attempts(writer, head)
        obligations = list(pending.order_by("requested_at"))
    # Safe roots were frozen under serialization. New attempts have generations
    # above every obligation; new captures can only pin these roots or their
    # descendants. Revoked old namespaces cannot register new submissions.
    writer.store.assert_visible(head)
    shard = writer.store.identity()
    complete = True
    for obligation in obligations:
        if not _finish_expiry(writer, head, obligation, keep, shard):
            complete = False
    with serialized_project(project_id):
        writer.lease.check()
        remaining = _pending(
            project_id, "metric_expiry", "metric_policy_replan"
        ).exists()
        MetricProjectRefresh.objects.filter(project_id=project_id).update(
            pending_expiry=not complete or remaining
        )
        return complete and not remaining


def _finish_expiry(writer, head, obligation, keep, shard) -> bool:
    """Discharge one expiry; False while a write of its namespace is unresolved."""
    project_id = writer.lease.project_id
    through = obligation.store_payload["through_generation"]
    # Recovery can enter here without purge_checkpoint, including a crash
    # immediately after logical publication. Attempt TTL is not permission to
    # retain expired PG preimages or frozen replay bytes.
    payloads = {
        "recovery_attempt": _recovery_attempt(head),
        "through_generation": through,
    }
    with serialized_project(project_id):
        writer.lease.check()
        _purge_terminal_payloads(project_id, **payloads)
        if _terminal_payloads(project_id, **payloads).exists():
            raise MetricStateConflict("physical expiry private scrub is incomplete")
    if obligation.store_payload.get("shard") != shard:
        raise MetricStateConflict("physical expiry store is not proven")
    params = {
        "purge_org": str(writer.org_id),
        "purge_project": str(project_id),
        "purge_through": through,
        "purge_keep": keep,
    }
    predicate = (
        "org_id = %(purge_org)s AND project_id = %(purge_project)s "
        "AND generation <= %(purge_through)s AND attempt_id NOT IN %(purge_keep)s"
    )
    # Prompt scrub, even while an old submission may still land.
    for table in TABLES.values():
        writer.store.delete(table, predicate, params)
    submissions = MetricErasureRequest.objects.filter(
        project_key=project_id,
        store_payload__protocol="metric_submission",
        store_payload__generation__lte=through,
    )
    if not _drained(submissions):
        return False
    # Logical publication already aborted old writers under the lifecycle key.
    # Their dispatch registration revalidates that state, so no new old-
    # namespace submission can appear after this barrier observation.
    for table in TABLES.values():
        _verified_delete(writer.store, table, predicate, params)
    # Saved SQL jobs can overlap the scrub. The pass start is a cutoff input,
    # not evidence that the final verification had finished.
    completed_at = writer.lease.clock()
    MetricErasureRequest.objects.filter(id=obligation.id).update(
        status="done",
        completed_at=completed_at,
        receipts={
            "write_barrier": {"drained": submissions.count()},
            "final_scrub": {
                "verified_tables": len(TABLES),
                "remaining": 0,
                "private_payloads_remaining": 0,
            },
        },
    )
    # Omission debts are discharged only by this verified all-revisions scrub,
    # never just by losing their last row in the current head.
    _pending(project_id, "metric_omission").filter(
        store_payload__through_generation__lte=through
    ).update(
        status="done",
        completed_at=completed_at,
        receipts={"expiry_scrub": {"through_generation": through}},
    )
    # Namespace receipts have served their proof; no private rows or unbounded
    # per-write history is required after completion.
    submissions.delete()
    return True


def finish_unpublished_replan(writer, *, discard_drafts=False):
    """Erase failed first-publication copies without creating an admission head.

    The durable policy debt authorizes cleanup, not calculation. Fence every
    existing draft, scrub the generation-bounded namespace, wait for synchronous
    submission receipts, and verify a second scrub before discharging the debt.
    Without a head there is no retained replacement checkpoint: finite-policy
    expiry and subject erasure conservatively discard ALL unpublished copies,
    including retained ones. Repair rediscovers source; no cursor is consumed.
    """
    project_id = writer.lease.project_id
    with serialized_project(project_id):
        writer.lease.check()
        state = MetricProjectRefresh.for_project(project_id)
        debts = _pending(project_id, "metric_policy_replan").filter(
            organization_key=writer.org_id,
            scope_kind="history",
            deletion_key__startswith="retention-replan:",
        )
        if state.head_manifest_id:
            return False
        if not debts.exists() and (
            discard_drafts
            or retention_cutoff(writer.retention_days(), now=writer.lease.clock())
            is not None
        ):
            # A pass_yield is not a policy-replan failure, but its frozen bytes
            # have the same source lifetime. Persist the normal cleanup debt
            # BEFORE deleting their only ledger, so interrupted scrubs retry.
            latest = (
                MetricRefreshAttempt.objects.filter(project_id=project_id)
                .order_by("-generation")
                .first()
            )
            if latest is not None:
                _intent(
                    organization_id=writer.org_id,
                    project_id=project_id,
                    scope="history",
                    deletion_key=f"retention-replan:{latest.id}",
                    store_payload={"protocol": "metric_policy_replan"},
                )
        ids = list(debts.values_list("id", flat=True))
        if not ids:
            # No draft, or this exact generation has already been scrubbed.
            return discard_drafts
        if MetricGenerationPin.objects.filter(
            project_id=project_id,
            invalidated_at__isnull=True,
            expires_at__gt=writer.lease.clock(),
            manifest__revoked_at__isnull=True,
        ).exists():
            raise MetricStateConflict("unpublished cleanup has a readable generation")
        through = state.generation_high_water
        MetricRefreshAttempt.objects.filter(
            project_id=project_id,
            generation__lte=through,
            state__in=MetricRefreshAttempt.OPEN_STATES,
        ).update(
            state="aborted",
            aborted_at=writer.lease.clock(),
            abort_reason="retention_replan",
        )
        _purge_terminal_payloads(project_id, through_generation=through)
        MetricProjectRefresh.objects.filter(project_id=project_id).update(
            pending_repair=True, pending_expiry=True
        )
    submissions = MetricErasureRequest.objects.filter(
        project_key=project_id,
        organization_key=writer.org_id,
        store_payload__protocol="metric_submission",
        store_payload__generation__lte=through,
    )
    if submissions.exclude(store_payload__shard=writer.store.identity()).exists():
        raise MetricStateConflict("unpublished cleanup store is not proven")
    params = {
        "erase_org": str(writer.org_id),
        "erase_project": str(project_id),
        "erase_through": through,
    }
    predicate = (
        "org_id = %(erase_org)s AND project_id = %(erase_project)s "
        "AND generation <= %(erase_through)s"
    )
    for table in TABLES.values():
        writer.store.delete(table, predicate, params)
    if not _drained(submissions):
        return False
    # Registration checks the attempt's open state under the lifecycle lock;
    # no old writer can register after the abort above. Late ACKs are not enough
    # without this second physical scrub of every old namespace.
    for table in TABLES.values():
        _verified_delete(writer.store, table, predicate, params)
    with serialized_project(project_id):
        writer.lease.check()
        _purge_terminal_payloads(project_id, through_generation=through)
        if _terminal_payloads(project_id, through_generation=through).exists():
            raise MetricStateConflict("unpublished private scrub is incomplete")
        MetricErasureRequest.objects.filter(id__in=ids).update(
            status="done",
            completed_at=writer.lease.clock(),
            receipts={
                "final_scrub": {
                    "through_generation": through,
                    "verified_tables": len(TABLES),
                    "remaining": 0,
                }
            },
        )
        submissions.delete()
        MetricProjectRefresh.objects.filter(project_id=project_id).update(
            pending_expiry=_pending(
                project_id, "metric_expiry", "metric_policy_replan"
            ).exists(),
            pending_repair=True,
        )
    return True


# -- erasure ------------------------------------------------------------------

# Entry fields that name a person or a conversation.
OWNER_KEYS = (
    "unit_id",
    "trace_id",
    "span_id",
    "raw_session_id",
    "canonical_session_id",
    "raw_user_id",
    "canonical_user_id",
)


def _erasure_handoff(handoff, request, erased_units: Iterable[str]):
    """Transfer unconsumed work, excluding the erased owners and their aliases.

    Preimages can be the only remaining owner link for a failed pass. Include
    them in the same victim closure used to copy stored fields, rather than
    preserving an erased alias or dropping every unrelated recovery nomination.
    """

    def identified(value):
        return isinstance(value, str) and bool(value.strip())

    # Absence is not an identity: sessionless owners share empty/blank slots.
    # Keep exact nonblank IDs (including their whitespace), never normalize
    # distinct identities into an alias while computing the victim closure.
    subjects = {value for value in request.subject_ids if identified(value)}
    erased = {value for value in erased_units if identified(value)}
    if request.scope_kind == "sessions":
        erased.update(subjects)
    owner_keys = ("unit_id", "raw_session_id", "canonical_session_id")

    def names(entry) -> set[str]:
        found = {entry[key] for key in owner_keys if identified(entry.get(key))}
        if entry.get("trace_id") and entry.get("span_id"):
            found.add(span_identity(entry["trace_id"], entry["span_id"]))
        return found

    def is_erased(entry):
        return bool(names(entry) & erased) or (
            request.scope_kind == "users"
            and any(
                entry.get(key) in subjects
                for key in ("raw_user_id", "canonical_user_id")
            )
        )

    entries = [entry for values in handoff.values() for entry in values]
    while True:
        previous = len(erased)
        for entry in entries:
            if is_erased(entry):
                erased.update(names(entry))
        if len(erased) == previous:
            break
    retained: dict[str, list] = {}
    for part, values in handoff.items():
        retained[part] = []
        for entry in values:
            if is_erased(entry):
                continue
            if (
                not any(entry.get(key) for key in OWNER_KEYS)
                and "bucket_start" in entry
            ):
                # Anonymous bucket nominations need no private group labels.
                entry = {
                    k: v for k, v in entry.items() if k in {"bucket_start", "level"}
                }
            retained[part].append(entry)
    return retained, erased


class _Subjects:
    """Which committed rows carry evidence of the erased users or sessions."""

    def __init__(self, request):
        self.ids = {str(value) for value in request.subject_ids}
        self.by_user = request.scope_kind == "users"

    def field(self, row) -> bool:
        owner = row["user_id"] if self.by_user else row["session_id"]
        if owner in self.ids or (not self.by_user and row["unit_id"] in self.ids):
            return True
        # Retention can scrub an owner link while it retains the younger span.
        # Without that lineage, drop unknown-owner span evidence conservatively,
        # never guess it is safe.
        return row["level"] == "span" and not owner

    def source(self, row) -> bool:
        kind = "user" if self.by_user else "session"
        return bool({row[f"raw_{kind}_id"], row[f"canonical_{kind}_id"]} & self.ids)

    def units(self, store, head, *, org_id, project_id) -> set[str]:
        """Units to remove: also a conversation that several users share.

        Its evidence includes the erased user's, so it goes rather than leak.
        """
        found: set[str] = set()
        scope = {"org_id": org_id, "project_id": project_id}
        for page in committed_pages(
            store,
            FIELD_VALUES,
            head,
            columns=("level", "unit_id", "session_id", "user_id"),
            **scope,
        ):
            found.update(row["unit_id"] for row in page if self.field(row))
        for page in committed_pages(store, SOURCE_DEPENDENCIES, head, **scope):
            for row in page:
                if self.source(row):
                    found.add(row["canonical_session_id"])
                    found.add(span_identity(row["trace_id"], row["span_id"]))
        return found - {""}


def _scrub_erasure_rows(store, request, predicates, params, **namespace):
    """Predicates address fenced namespaces. Only a post-drain scrub is final."""
    submissions = MetricErasureRequest.objects.filter(
        organization_key=request.organization_key,
        store_payload__protocol="metric_submission",
        **namespace,
    )
    if request.project_key:
        submissions = submissions.filter(project_key=request.project_key)
    drained = submissions.filter(
        Q(receipts__synchronous_response__drained=1)
        | Q(receipts__retired_store__erasure_performed=False),
        status="done",
    )
    # NOT IN a positive proof query: a missing JSON receipt is not a drain.
    pending = submissions.exclude(pk__in=drained.values("pk"))
    if pending.exists():
        # Promptly remove existing rows even when a dispatched write is stuck.
        for table, predicate in predicates:
            store.delete(table, predicate, params)
        if pending.exists():
            raise MetricStateConflict("live write drainage is pending")
    for table, predicate in predicates:
        _verified_delete(store, table, predicate, params)


def _finish_subject_erasure(writer, store, request, manifest, base, params):
    attempt = manifest.published_by
    with serialized_project(request.project_key):
        writer.lease.check()
        current = MetricProjectRefresh.for_project(request.project_key).head_manifest
        if current is None or current.id != manifest.id or current.revoked_at:
            raise MetricStateConflict("subject erasure checkpoint changed")
        old = list(
            MetricReadManifest.objects.filter(project_id=request.project_key)
            .exclude(id=manifest.id)
            .values_list("id", flat=True)
        )
        revoke_generations(request.project_key, reason="erased", manifest_ids=old)
        # A pre-checkpoint attempt may have started without a parent manifest.
        MetricRefreshAttempt.objects.filter(
            project_id=request.project_key,
            generation__lte=attempt.generation,
            state__in=MetricRefreshAttempt.OPEN_STATES,
        ).update(
            state="aborted",
            aborted_at=writer.lease.clock(),
            abort_reason="generation_revoked",
        )
    with serialized_project(request.project_key):
        writer.lease.check()
        _purge_terminal_payloads(
            request.project_key,
            recovery_attempt=_recovery_attempt(manifest),
            through_generation=attempt.generation,
        )
    predicate = (
        base + " AND generation <= %(erase_through)s AND attempt_id != %(erase_new)s"
    )
    _scrub_erasure_rows(
        store,
        request,
        [(table, predicate) for table in TABLES.values()],
        {**params, "erase_new": str(attempt.id), "erase_through": attempt.generation},
        store_payload__generation__lte=attempt.generation,
    )
    writer.lease.check()
    return {"manifest": str(manifest.id)}


def purge_by_scope(store, request, *, writer=None):
    if writer is not None:
        return _purge_with_writer(writer, store, request)
    return _purge_by_scope(store, request)


@_close_failed_attempts
def _purge_with_writer(writer, store, request):
    return _purge_by_scope(store, request, writer=writer)


def _purge_by_scope(store, request, *, writer=None):
    """Live-row entry point; the caller owns snapshot cleanup and receipts.

    Durable request keys work after PG parent deletion. User/session erasure
    requires a writer while a project still exists, so unrelated rows get a
    complete checkpoint and every total that counted an erased unit is rebuilt.
    This function NEVER marks the whole erasure request done.
    """
    if connection.in_atomic_block:
        raise MetricStateConflict("physical purge requires an outer commit boundary")
    kind = request.scope_kind
    if kind == "version" and type(request.store_payload.get("version")) is not int:
        raise MetricStateConflict("version erasure lacks physical ordinal")
    if kind == "run":
        return {"live_rows": "not_applicable"}
    params: dict[str, object] = {
        "erase_org": str(request.organization_key),
        "erase_project": str(request.project_key),
    }
    base = "org_id = %(erase_org)s"
    if request.project_key:
        base += " AND project_id = %(erase_project)s"
    if kind == "history":
        return _purge_history(store, request, base, params)
    if kind in {"users", "sessions"}:
        if writer is None or str(writer.lease.project_id) != str(request.project_key):
            raise MetricStateConflict("subject erasure requires a project writer")
        return _purge_subjects(writer, store, request, base, params)
    if kind not in {"organization", "project", "metric", "version"}:
        raise ValueError("unsupported live erasure scope")
    # Parent-independent intents may reach this path after the project vanished.
    projects = (
        [request.project_key]
        if request.project_key
        else list(
            MetricProjectRefresh.objects.filter(
                project__organization_id=request.organization_key
            ).values_list("project_id", flat=True)
        )
    )
    for project in projects:
        _fence_project(project, request)
    predicates = []
    for table in TABLES.values():
        predicate = base
        if kind in {"metric", "version"}:
            scoped = _definition_predicate(table, request, params)
            if scoped is None:
                continue
            predicate += scoped
        predicates.append((table, predicate))
    _scrub_erasure_rows(store, request, predicates, params)
    return {"live_rows": "purged"}


def _definition_predicate(table: MetricTable, request, params) -> str | None:
    """Rows of one metric or version, or None for a table that names neither."""
    prefix = "field" if "field_id" in table.columns else "metric"
    if f"{prefix}_id" not in table.columns:
        return None
    params["erase_metric"] = str(request.metric_key)
    predicate = f" AND {prefix}_id = %(erase_metric)s"
    if request.scope_kind == "version":
        # The durable version UUID needs its physical ordinal in the intent;
        # never guess it after a parent cascade deleted the row.
        ordinal = request.store_payload.get("version")
        if not ordinal:
            raise MetricStateConflict("version erasure lacks physical ordinal")
        params["erase_version"] = ordinal
        predicate += f" AND {prefix}_version = %(erase_version)s"
    return predicate


def _fence_project(project, request):
    """Revoke what an erased scope covers before any row is deleted."""
    with serialized_project(project):
        # Discovery can precede attempt registration. Invalidate the old lease
        # before any deletes; begin() fences new attempts while the request
        # runs, including copies from a still-live head.
        MetricProjectRefresh.objects.filter(project_id=project).update(
            lease_token=None, lease_expires_at=None, lease_holder=""
        )
        if request.scope_kind in {"metric", "version"}:
            versions = DerivedMetricVersion.objects.filter(metric_id=request.metric_key)
            if request.scope_kind == "version":
                versions = versions.filter(id=request.version_key)
            version_ids = list(versions.values_list("id", flat=True))
            revoke_generations(
                project, reason="erased", definition_version_ids=version_ids
            )
            if not version_ids:
                # After hard deletion there is no definition left to revoke.
                # A writer may already have frozen its bytes from the head.
                MetricRefreshAttempt.objects.filter(
                    project_id=project, state__in=MetricRefreshAttempt.OPEN_STATES
                ).update(
                    state="aborted",
                    aborted_at=timezone.now(),
                    abort_reason="generation_revoked",
                )
        else:
            revoke_generations(project, reason="erased")
        _purge_terminal_payloads(project)


def _purge_history(store, request, base, params):
    if request.store_payload.get("protocol") in {
        "metric_expiry",
        "metric_submission",
        "metric_checkpoint_layout",
        "metric_policy_replan",
        "metric_omission",
    }:
        raise MetricStateConflict(
            "writer quiescence receipt requires the expiry protocol"
        )
    ids = tuple(str(UUID(a["id"])) for a in request.store_payload.get("attempts", []))
    if ids:
        predicate = base + " AND attempt_id IN %(erase_attempts)s"
        params["erase_attempts"] = ids
        if request.claim_token is None:
            # collect_garbage runs an early, best-effort purge. It doesn't
            # issue receipts or wait for a previously dispatched write.
            for table in TABLES.values():
                store.delete(table, predicate, params)
        else:
            _scrub_erasure_rows(
                store,
                request,
                [(table, predicate) for table in TABLES.values()],
                params,
                store_payload__attempt__in=list(ids),
            )
    return {"attempt_count": len(ids)}


def _purge_subjects(writer, store, request, base, params):
    """Publish a checkpoint without the subjects, then delete every older row."""
    project_id = request.project_key
    # Remaps can expand the subject set between claims. Never reuse a checkpoint
    # merely because an earlier claim carried this request ID.
    digest = MetricErasureRequest._subject_digest(request.subject_ids, str(request.id))
    with serialized_project(project_id):
        head = MetricProjectRefresh.for_project(project_id).head_manifest
        if head is not None and head.revoked_at:
            raise MetricStateConflict(
                "subject erasure requires a usable source manifest"
            )
    if head is None:
        # No committed values exist to preserve. Scrub all unpublished copies
        # under the same generation fence and late-write barrier, rather than
        # leaving a paused first publication uneraseable.
        if not finish_unpublished_replan(writer, discard_drafts=True):
            raise MetricStateConflict("unpublished erasure drainage is pending")
        return {"unpublished_drafts_dropped": True}
    store.assert_visible(head)
    done = head.published_by.source_ceilings
    if (
        done.get("erasure") == str(request.id)
        and done.get("erasure_scope_digest") == digest
    ):
        # A retry after publication needs only the physical phase.
        return _finish_subject_erasure(writer, store, request, head, base, params)
    subjects = _Subjects(request)
    victims = subjects.units(
        store, head, org_id=request.organization_key, project_id=project_id
    )
    handoff: dict[str, list] = {}
    if recovery := _recovery_attempt(head):
        for chunk in recovery.ledger_chunks.exclude(part="cleanup_intent"):
            handoff.setdefault(chunk.part, []).extend(chunk.payload)
    handoff, erased = _erasure_handoff(handoff, request, victims)

    def erased_field(row):
        return row["unit_id"] in erased or subjects.field(row)

    def erased_source(row):
        return (
            subjects.source(row)
            or row["canonical_session_id"] in erased
            or span_identity(row["trace_id"], row["span_id"]) in erased
        )

    with serialized_project(project_id):
        current = MetricProjectRefresh.for_project(project_id).head_manifest
        if current is None or current.id != head.id or current.revoked_at:
            raise MetricStateConflict("subject erasure base changed")
        attempt = writer.begin(
            purpose="compaction",
            ceilings={
                "erasure": str(request.id),
                "erasure_scope_digest": digest,
                "recovery_pending": bool(recovery),
            },
            ledger=handoff,
        )
    HeadCopy(
        writer, head, erased=erased_field, erased_source=erased_source
    ).freeze(attempt)
    writer.seal(attempt)
    manifest = writer.stage_and_publish(attempt)
    return _finish_subject_erasure(writer, store, request, manifest, base, params)
