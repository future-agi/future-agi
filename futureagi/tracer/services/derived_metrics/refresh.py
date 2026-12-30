"""Bounded, replayable project refreshes using the Postgres publication ledger.

A pass reads bounded pages of telemetry and of the pinned manifest, computes the
complete old/new/vanished rows in Python and freezes them as text in the attempt's
ledger. All of that precedes the FIRST insert. Output is kept in bounded,
append-only cleanup-intent chunks; MetricAttemptBatch references those chunks.
A failed staging pass resumes these exact bytes and never reads the source again
to reconstruct its plan.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import structlog
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, transaction
from django.db.models import BigIntegerField, Count, Max, Q, Sum
from django.db.models.functions import Cast

from tracer.models.derived_metric import (
    LEDGER_CHUNK_MAX_KEYS,
    MAX_MANIFEST_DELTAS,
    MetricAttemptBatch,
    MetricAttemptLedgerChunk,
    MetricLedgerConflict,
    MetricProjectRefresh,
    MetricReadManifest,
    MetricRefreshAttempt,
    MetricStateConflict,
    row_version,
)
from tracer.services.derived_metrics.bounded_reads import (
    MAX_KEY_IN_ITEMS,
    Overlay,
    field_window_pages,
    read_committed,
    read_keys,
)
from tracer.services.derived_metrics.buckets import (
    fold_parts,
    live_parts,
    merge_buckets,
    replacement_rows,
)
from tracer.services.derived_metrics.changes import (
    MAX_KEYS,
    Dependency,
    SourceKey,
    latest_membership,
)
from tracer.services.derived_metrics.deletion_protocol import (
    _intent,
    collect_history,
    serialized_project,
    unreachable_closed_attempts,
)
from tracer.services.derived_metrics.lease import MetricPassYield
from tracer.services.derived_metrics.publication import (
    MAX_BATCH_ROWS,
    MAX_COMPACTION_ROWS,
    FrozenRows,
    batches,
    physical_table,
)
from tracer.services.derived_metrics.queries import Scope
from tracer.services.derived_metrics.settle import UnitState, committed_unit_states
from tracer.services.derived_metrics.sources import parse_span_identity, span_identity
from tracer.services.derived_metrics.storage import (
    BUCKET_TOTALS,
    FIELD_VALUES,
    NIL_ID,
    RETIRED_PARTS,
    SOURCE_DEPENDENCIES,
    TABLES,
    UNIT_STATE,
    from_ns,
    quarter,
    to_ns,
    utc,
)
from tracer.services.derived_metrics.unit_reads import (
    ConversationCapture,
    capture_batches,
    span_field_pages,
)

logger = structlog.get_logger(__name__)

QUARTER = timedelta(minutes=15)
MAX_PASS_UNITS = 50_000
# Adjacent dirty quarters captured by one statement window (one day).
MAX_RUN_QUARTERS = 96
# Quarters whose bucket parts are held in memory together.
QUARTERS_PER_FOLD = 96
# Spans whose membership one publication may record.
MAX_CAPTURE_DEPENDENCIES = 100 * MAX_KEYS
# A pass that stops at its soft budget aborts its attempt with this reason;
# the next pass carries its ledger and marks it carried (abort_stale).
PASS_YIELD = "pass_yield"
PASS_YIELD_CARRIED = "pass_yield_carried"
DEFAULT_PASS_MAX_CAPTURES = 48
DEFAULT_PASS_SOFT_MARGIN_SECONDS = 200
# A head carries at most this many deltas: a pass compacts once it reaches it,
# before beginning its own attempt, so that attempt publishes at most this many.
# Every delta publication passes that trigger (retention and erasure publish
# checkpoints), so 19 keeps one spare under MAX_MANIFEST_DELTAS.
DEFAULT_DELTAS_BEFORE_COMPACTION = 19


def pass_max_captures():
    """Most capture statements a pass plans (METRICS_PASS_MAX_CAPTURES).

    10M: one capture took about 3.5 s, so 48 is about 170 s of a 540 s pass.
    A project that yields lowers its own budget below this (pass_capture_budget).
    """
    value = getattr(settings, "METRICS_PASS_MAX_CAPTURES", DEFAULT_PASS_MAX_CAPTURES)
    if type(value) is not int or not 1 <= value <= 10_000:
        raise ImproperlyConfigured(
            "METRICS_PASS_MAX_CAPTURES must be an integer from 1 to 10000"
        )
    return value


def pass_soft_margin_seconds():
    """Seconds before the pass deadline at which a pass stops cleanly."""
    value = getattr(
        settings, "METRICS_PASS_SOFT_MARGIN_SECONDS", DEFAULT_PASS_SOFT_MARGIN_SECONDS
    )
    if type(value) is not int or not 30 <= value <= 500:
        raise ImproperlyConfigured(
            "METRICS_PASS_SOFT_MARGIN_SECONDS must be an integer from 30 to 500"
        )
    return value


def capture_budget(state):
    """Capture statements this project's next pass may plan."""
    configured = pass_max_captures()
    learned = getattr(state, "pass_capture_budget", None)
    return configured if learned is None else min(configured, learned)


def estimated_captures(definitions, unit_count):
    """Capture statements a pass over ``unit_count`` conversations runs.

    One per conversation-backed definition per 500-unit batch.
    """
    fields = sum(1 for d in definitions if getattr(d, "level", "") != "span")
    return fields * -(-unit_count // MAX_BATCH_ROWS)


DEFAULT_HISTORY_GC_GRACE_SECONDS = 1800


def history_gc_grace():
    """How long a closed, unreachable attempt keeps its stored rows.

    Longer than a lease (5 minutes), a request pin (5 minutes) and a statement
    (60 seconds). Configurable: METRICS_HISTORY_GC_GRACE_SECONDS, 600 to 604800.
    """
    value = getattr(
        settings, "METRICS_HISTORY_GC_GRACE_SECONDS", DEFAULT_HISTORY_GC_GRACE_SECONDS
    )
    if type(value) is not int or not 600 <= value <= 604_800:
        raise ImproperlyConfigured(
            "METRICS_HISTORY_GC_GRACE_SECONDS must be an integer from 600 to 604800"
        )
    return timedelta(seconds=value)


def deltas_before_compaction():
    """Deltas a head may carry before the next pass compacts it.

    Configurable: METRICS_MAX_DELTAS_BEFORE_COMPACTION, 1 to 19.
    """
    value = getattr(
        settings,
        "METRICS_MAX_DELTAS_BEFORE_COMPACTION",
        DEFAULT_DELTAS_BEFORE_COMPACTION,
    )
    maximum = MAX_MANIFEST_DELTAS - 1
    if type(value) is not int or not 1 <= value <= maximum:
        raise ImproperlyConfigured(
            f"METRICS_MAX_DELTAS_BEFORE_COMPACTION must be an integer from 1 to {maximum}"
        )
    return value


TABLE_KINDS = {
    "field_values": FIELD_VALUES,
    "bucket_totals": BUCKET_TOTALS,
    "unit_state": UNIT_STATE,
    "source_dependencies": SOURCE_DEPENDENCIES,
    "bucket_retired_parts": RETIRED_PARTS,
}
TABLE_KIND = {table.name: kind for kind, table in TABLE_KINDS.items()}


def _json(value):
    return json.loads(json.dumps(value, default=str))


class MetricAdmissionUnproven(MetricStateConflict):
    code = "metric_admission_unproven"


class MetricRetentionChanged(MetricStateConflict):
    code = "metric_retention_replan"


def captured_through(ceilings):
    """An attempt's capture high-water: its own as_of or the inherited one."""
    values = [
        datetime.fromisoformat(str(value))
        for value in (ceilings.get("captured_through"), ceilings.get("as_of"))
        if value
    ]
    if not values:
        return None
    latest = max(v if v.tzinfo else v.replace(tzinfo=UTC) for v in values)
    return latest


def admission_requires_proof(head):
    """Whether units without committed anchors must prove they are not retired.

    Only once a purge retired live published unit evidence (R02, TH-8975). A
    floor recorded before that was tracked may have, so it still requires it.
    """
    if head is None:
        return False
    ceilings = head.published_by.source_ceilings
    return bool(ceilings.get("retention_floor")) and bool(
        ceilings.get("retention_retired_live", True)
    )


class RefreshWriter:
    def __init__(self, lease, store, *, org_id, workspace_id=None, retention_days=None):
        self.lease, self.store = lease, store
        self.org_id, self.workspace_id = org_id, workspace_id
        # Discovery refresh MUST receive a live organization-policy loader.
        # Low-level replay/compaction may omit it; neither discovers new evidence.
        self.retention_days = retention_days
        self._batch_numbers = {}
        self._batch_context = None
        # Overrides METRICS_MAX_DELTAS_BEFORE_COMPACTION for one call.
        self.deltas_before_compaction = None

    def _next_batch_number(self, attempt, kind):
        # A rolled-back preparation must not reuse its in-memory counter. Django
        # removes exited atomic blocks on both commit and rollback; retaining the
        # objects (rather than their ids) also prevents identity reuse.
        context = tuple(connection.atomic_blocks)
        if context != self._batch_context:
            self._batch_numbers.clear()
            self._batch_context = context
        key = (attempt.id, kind)
        if key not in self._batch_numbers:
            # One JSON scan per (attempt, table, preparation), NOT per page. No
            # migration is needed; restart derives the durable maximum, not COUNT
            # (which would reuse a number if historical numbering has gaps).
            last = MetricAttemptLedgerChunk.objects.filter(
                attempt=attempt,
                part="cleanup_intent",
                payload__0__kind="frozen_batch",
                payload__0__table=kind,
            ).aggregate(last=Max(Cast("payload__0__batch_no", BigIntegerField())))[
                "last"
            ]
            self._batch_numbers[key] = 0 if last is None else last + 1
        return self._batch_numbers[key]

    def begin(self, *, purpose="incremental", ceilings=None, versions=(), ledger=None):
        with serialized_project(self.lease.project_id):
            self.lease.check()
            from tracer.services.derived_metrics.erasure_install import writer_fences

            # Existing attempts are fenced before deletion. Don't let a new
            # writer stage copies while the physical scrub is in progress.
            fences = writer_fences(self.org_id).filter(
                Q(scope_kind="organization")
                | Q(scope_kind="project", project_key=self.lease.project_id)
                # A compaction can copy a deleted definition's rows until
                # its physical purge is over. Fence new writers only while
                # that narrower cleanup is actually running.
                | Q(
                    scope_kind__in=["metric", "version"],
                    project_key=self.lease.project_id,
                    status="running",
                )
            )
            if fences.exists():
                raise MetricStateConflict("project erasure is in progress")
            ceilings = dict(ceilings or {})
            if self.retention_days is not None:
                # check_current_retention compares it at publication. A caller
                # that chose its rows already passes the policy it chose under.
                ceilings.setdefault("retention_days", self.retention_days())
            state = MetricProjectRefresh.for_project(self.lease.project_id)
            head = state.head_manifest
            # A checkpoint may advance no cursor of its own. Preserve the
            # copied head's consumed cut so an old pin never borrows a later
            # publication's watermark when another writer advances the project.
            ceilings["read_watermark_ns"] = state.watermark_ns
            inherited = (
                head.published_by.source_ceilings.get("retention_floor")
                if head
                else None
            )
            floors = [
                datetime.fromisoformat(str(v))
                for v in (inherited, ceilings.get("retention_floor"))
                if v
            ]
            if head and (
                head.published_by.source_ceilings.get("recovery_blocked")
                or MetricRefreshAttempt.blocked_expiry_handoffs(head).exists()
            ):
                ceilings["recovery_blocked"] = True
            private_cleanup = [
                value
                for value in (
                    head.published_by.source_ceilings.get("private_cleanup_through")
                    if head
                    else None,
                    ceilings.get("private_cleanup_through"),
                )
                if value is not None
            ]
            if private_cleanup:
                ceilings["private_cleanup_through"] = max(private_cleanup)
            inherited_ceilings = head.published_by.source_ceilings if head else {}
            captured = [
                value
                for value in (
                    captured_through(inherited_ceilings),
                    captured_through(ceilings),
                )
                if value is not None
            ]
            if captured:
                # Capture high-water (every capture reads created_at <= as_of),
                # carried through compactions for retention_floor_at.
                ceilings["captured_through"] = max(captured).isoformat()
            if floors:
                # Nonidentifying, immutable privacy boundary follows every new
                # head/checkpoint, so GC and a larger org horizon cannot restore
                # purged unit evidence via an ordinary incremental refresh.
                ceilings["retention_floor"] = max(floors).isoformat()
                # Admission terms (retention._floor_ceilings): a purge that
                # stamps them decides them; otherwise they are inherited. A
                # floor recorded without them (stamped before they existed, or
                # supplied directly) may have retired live units: it requires
                # proof and exempts nothing.
                for key, default in (
                    ("retention_retired_live", True),
                    ("retention_floor_at", None),
                    ("retention_floor_set_at", None),
                    ("retention_floor_days", None),
                ):
                    if key not in ceilings:
                        ceilings[key] = inherited_ceilings.get(key, default)
            attempt = MetricRefreshAttempt.prepare(
                self.lease.project_id,
                purpose=purpose,
                source_ceilings=_json(ceilings),
                metric_versions=_json(list(versions)),
                **self.lease.check(),
            )
            for part, values in (ledger or {}).items():
                self.append(attempt, part, values)
            return attempt

    def append(self, attempt, part, entries):
        last = MetricAttemptLedgerChunk.objects.filter(
            attempt=attempt, part=part
        ).aggregate(last=Max("chunk_no"))["last"]
        count = 0 if last is None else last + 1
        entries = _json(list(entries))
        for offset in range(0, len(entries), LEDGER_CHUNK_MAX_KEYS):
            MetricRefreshAttempt.append_ledger_chunk(
                attempt.id,
                part=part,
                chunk_no=count,
                keys=entries[offset : offset + LEDGER_CHUNK_MAX_KEYS],
                **self.lease.check(),
            )
            count += 1

    def freeze(self, attempt, table, rows, *, row_limit=MAX_BATCH_ROWS):
        """Stamp and freeze logical rows while PREPARED; returns how many.

        Row sequences are allocated page by page. Only a checkpoint may use the
        large page. Nothing is sent to the store here.
        """
        if row_limit != MAX_BATCH_ROWS and (
            row_limit != MAX_COMPACTION_ROWS or attempt.purpose != "compaction"
        ):
            raise ValueError("large metric pages require a checkpoint attempt")
        physical = physical_table(table, checkpoint=attempt.purpose == "compaction")
        version = physical.version_column
        kind = TABLE_KIND[table.name]
        batch_no = self._next_batch_number(attempt, kind)
        total = 0
        for page in batches(
            physical, self._stamped(attempt, physical, rows), row_limit=row_limit
        ):
            self.lease.keepalive()
            first, last = MetricProjectRefresh.allocate_row_sequences(
                self.lease.project_id, count=len(page), **self.lease.fence()
            )
            payload = FrozenRows.freeze(
                physical,
                (
                    {**row, version: row_version(attempt.fencing_epoch, first + offset)}
                    for offset, row in enumerate(page)
                ),
                row_limit=row_limit,
            )
            entry = {
                "kind": "frozen_batch",
                "table": kind,
                "batch_no": batch_no,
                "rows": list(payload.rows),
                "row_limit": row_limit,
                "sha256": payload.digest,
                "first": first,
                "last": last,
            }
            try:
                self.append(attempt, "cleanup_intent", [entry])
            except Exception:
                # An acknowledgement can be lost after a durable append.
                # Re-derive from storage if this writer is retried in-process.
                self._batch_numbers.pop((attempt.id, kind), None)
                raise
            batch_no += 1
            self._batch_numbers[attempt.id, kind] = batch_no
            total += len(page)
        return total

    def _stamped(self, attempt, table, rows):
        workspace = {"workspace_id": self.workspace_id or NIL_ID}
        stamp = {
            "org_id": self.org_id,
            "project_id": self.lease.project_id,
            "generation": attempt.generation,
            "attempt_id": attempt.id,
            # The widest version, so a page's size is measured with room for it.
            table.version_column: (1 << 64) - 1,
        }
        for row in rows:
            yield {**workspace, **row, **stamp}

    def plans(self, attempt, *, kind=None):
        for chunk in (
            MetricAttemptLedgerChunk.objects.filter(
                attempt=attempt, part="cleanup_intent"
            )
            .order_by("chunk_no")
            .iterator(chunk_size=1)
        ):
            for entry in chunk.payload:
                if entry.get("kind") == "frozen_batch" and (
                    kind is None or entry["table"] == kind
                ):
                    yield entry

    def seal(self, attempt, *, cursors=None, publication=None):
        self.append(
            attempt,
            "cleanup_intent",
            [
                {
                    "kind": "publication",
                    "cursors": _json(cursors or {}),
                    **_json(publication or {}),
                }
            ],
        )
        metadata = MetricAttemptLedgerChunk.objects.filter(attempt=attempt).aggregate(
            chunks=Count("id"), keys=Sum("key_count")
        )
        MetricRefreshAttempt.seal_ledger(
            attempt.id,
            expected_chunks=metadata["chunks"],
            expected_keys=metadata["keys"] or 0,
            **self.lease.check(),
        )

    def stage_and_publish(self, attempt, *, source_cut=None):
        """Do not publish a frozen plan that violates the CURRENT policy."""
        try:
            return self._stage_and_publish(attempt, source_cut=source_cut)
        except MetricRetentionChanged:
            with serialized_project(self.lease.project_id):
                _intent(
                    organization_id=self.org_id,
                    project_id=self.lease.project_id,
                    scope="history",
                    deletion_key=f"retention-replan:{attempt.id}",
                    store_payload={"protocol": "metric_policy_replan"},
                )
                MetricProjectRefresh.objects.filter(
                    project_id=self.lease.project_id
                ).update(
                    pending_expiry=True, last_error_code=MetricRetentionChanged.code
                )
                MetricRefreshAttempt.abort(
                    attempt.id, reason=PASS_YIELD, **self.lease.check()
                )
            raise

    def _stage_and_publish(self, attempt, *, source_cut=None):
        """Idempotent after partial staging OR a lost publish acknowledgement."""
        attempt.refresh_from_db()
        if source_cut is not None or "a01_source_cut" in attempt.source_ceilings:
            from tracer.services.derived_metrics.base_list_current_source_publication import (
                source_cut_ceilings,
            )

            if (
                attempt.source_ceilings.get("a01_source_cut")
                != source_cut_ceilings(source_cut)["a01_source_cut"]
            ):
                raise MetricLedgerConflict("frozen source cut changed on replay")
        if attempt.state == "committed":
            return MetricReadManifest.objects.get(published_by=attempt)
        self.lease.check()
        if attempt.expires_at <= self.lease.clock():
            raise MetricStateConflict("attempt expired")
        if attempt.state == "prepared":
            MetricRefreshAttempt.transition(
                attempt.id,
                from_state="prepared",
                to_state="staging",
                **self.lease.fence(),
            )
        elif attempt.state not in {"staging", "verified"}:
            raise MetricStateConflict("attempt is not recoverable")
        receipts = []
        for plan in self.plans(attempt):
            self.lease.keepalive()
            if (
                plan.get("row_limit", MAX_BATCH_ROWS) != MAX_BATCH_ROWS
                and attempt.purpose != "compaction"
            ):
                raise MetricLedgerConflict("large frozen page requires compaction")
            payload = FrozenRows.from_plan(plan)
            if payload.digest != plan["sha256"]:
                raise MetricLedgerConflict("frozen replay hash mismatch")
            table = physical_table(
                TABLE_KINDS[plan["table"]], checkpoint=attempt.purpose == "compaction"
            )
            if attempt.state != "verified":
                batch = MetricAttemptBatch.freeze(
                    attempt.id,
                    table_name=plan["table"],
                    batch_no=plan["batch_no"],
                    row_count=len(payload.rows),
                    payload_sha256=payload.digest,
                    payload_ref=f"ledger:{plan['table']}:{plan['batch_no']}",
                    row_sequences=(plan["first"], plan["last"]),
                    **self.lease.check(),
                )
                if batch.verified_at is None:
                    # A late INSERT after this check is harmless to logical reads:
                    # its revoked attempt is never in a replacement manifest.
                    self.submit(attempt, batch, table, payload)
                    actual = self.store.verify(table, attempt, batch)
                    MetricAttemptBatch.record_receipt(
                        batch.id,
                        visible_row_count=actual["count"],
                        visible_sha256=actual["sha256"],
                        **self.lease.check(),
                    )
            receipts.append(
                {
                    "table": table.name,
                    "batch": plan["batch_no"],
                    "attempt": str(attempt.id),
                    "count": len(payload.rows),
                    "sha256": payload.digest,
                }
            )
        shard = self.store.identity()
        if attempt.purpose != "compaction" and attempt.parent_manifest_id:
            self.store.assert_visible(attempt.parent_manifest)
        with serialized_project(attempt.project_id):
            self.check_current_retention(attempt)
            if attempt.state != "verified":
                MetricRefreshAttempt.transition(
                    attempt.id,
                    from_state="staging",
                    to_state="verified",
                    **self.lease.check(),
                )
            controls = [
                entry
                for chunk in MetricAttemptLedgerChunk.objects.filter(
                    attempt=attempt,
                    part="cleanup_intent",
                    payload__0__kind="publication",
                )
                for entry in chunk.payload
                if entry.get("kind") == "publication"
            ]
            if len(controls) != 1:
                raise MetricLedgerConflict("missing frozen publication intent")
            parent_receipts = (
                attempt.parent_manifest.visibility_receipts
                if attempt.parent_manifest_id
                else {}
            )
            if attempt.purpose != "compaction" and parent_receipts:
                receipts = parent_receipts["batches"] + receipts
            from tracer.services.derived_metrics.backfill import (
                apply_publication,
                check_backfill_publication,
                check_repair_publication,
                publication_horizon,
                retire_omitted_versions,
                strip_private_positions,
            )

            check_backfill_publication(self, controls[0])
            check_repair_publication(self, controls[0])
            retire_omitted_versions(self, attempt, controls[0])
            cursors = controls[0]["cursors"]
            strip, horizon = publication_horizon(self, attempt)
            if strip and cursors.get("reconciliation_cursor") is not None:
                # A frozen repair proposal must not publish a keyset that aged
                # out after planning; its non-identifying progress still lands.
                cursors = {
                    **cursors,
                    "reconciliation_cursor": strip_private_positions(
                        cursors["reconciliation_cursor"], cutoff=horizon
                    )[0],
                }
            # Manifest, coverage/progress and active semantics share this outer
            # transaction/project lock. Failure rolls the WHOLE switch back.
            manifest = MetricReadManifest.publish(
                attempt.id,
                cursors=cursors,
                source_cut=source_cut,
                visibility_receipts={"shard": shard, "batches": receipts},
                **self.lease.check(),
            )
            apply_publication(self, attempt, controls[0])
            if self.retention_days is not None and (
                attempt.source_ceilings.get("logical_expiry")
                or "as_of" in attempt.source_ceilings
            ):
                from tracer.models.derived_metric import MetricErasureRequest

                # A plain checkpoint cannot discharge policy replanning. Only
                # a fresh, current-policy-verified publication consumes this root.
                MetricErasureRequest.objects.filter(
                    project_key=attempt.project_id,
                    store_payload__protocol="metric_policy_replan",
                ).exclude(status="done").update(
                    status="done",
                    completed_at=self.lease.clock(),
                    receipts={"publication": {"verified": 1}},
                )
            return manifest

    def check_current_retention(self, attempt):
        """Refuse a plan frozen under a longer retention policy than today's.

        Runs in the publication transaction. Every frozen row was kept by the
        cutoff of that policy, and the cutoff itself moves with the clock, so it
        is the policy that is compared, not the oldest row. A plan is published
        only under the lease that made it. A unit that crosses the cutoff in that
        time is like one that crosses it just after publication: every read
        refuses it at once and the next expiry removes it.
        """
        planned = attempt.source_ceilings.get("retention_days")
        if self.retention_days is None or planned is None:
            return
        from django.apps import apps

        apps.get_model("accounts", "Organization")._base_manager.select_for_update(
            no_key=True
        ).get(id=self.org_id)
        current = self.retention_days()
        # Zero or less keeps everything.
        if current > 0 and (planned <= 0 or current < planned):
            raise MetricRetentionChanged("retention policy changed; replan required")

    def submit(self, attempt, batch, table, payload):
        """Register BEFORE sending; only a synchronous server response drains it.

        The receipt is deliberately independent of private ledger/attempt GC. A
        lost connection or worker crash leaves an unresolved obligation, not a
        false cancellation receipt. A retry's success cannot acknowledge an
        earlier ambiguous submission. Exclusion fences all later registrations.
        """
        from tracer.models.derived_metric import MetricErasureRequest

        shard = self.store.identity()
        with transaction.atomic(durable=True), serialized_project(attempt.project_id):
            MetricRefreshAttempt._locked_open(
                attempt.id, **self.lease.check(), state="staging"
            )
            submission = _intent(
                organization_id=self.org_id,
                project_id=attempt.project_id,
                scope="history",
                store_payload={
                    "protocol": "metric_submission",
                    "attempt": str(attempt.id),
                    "generation": attempt.generation,
                    "batch": batch.batch_no,
                    "table": table.name,
                    "shard": shard,
                },
            )
        self.store.insert(table, payload)
        # No lease requirement: this acknowledges transport completion, NOT
        # permission to publish. It remains valid after writer exclusion.
        MetricErasureRequest.objects.filter(id=submission.id).update(
            status="done",
            completed_at=self.lease.clock(),
            receipts={"synchronous_response": {"drained": 1}},
        )

    def abort_stale(self, *, abort=True):
        """Return original work, including a retention checkpoint's durable handoff.

        With abort=True the caller holds project serialization until its successor
        ledger is durable. Retention uses abort=False while classifying outside
        that transaction, then atomically transfers the handoff and aborts its
        predecessors. A crash must never leave only an in-memory copy.
        """
        entries: dict[str, list] = {
            part: [] for part in MetricAttemptLedgerChunk.Part.values
        }
        head = MetricProjectRefresh.for_project(self.lease.project_id).head_manifest
        if head and head.published_by.source_ceilings.get("recovery_pending"):
            for chunk in head.published_by.ledger_chunks.exclude(part="cleanup_intent"):
                entries[chunk.part].extend(chunk.payload)
        # A pass that stopped at its soft budget aborted its own attempt
        # (yield_if_late): carry its ledger, which already holds every earlier
        # handoff, exactly as for an open one. Marked carried with the
        # successor's ledger, in the caller's transaction, so it is taken once.
        yielded = list(
            MetricRefreshAttempt.objects.filter(
                project_id=self.lease.project_id,
                state=MetricRefreshAttempt.State.ABORTED,
                abort_reason=PASS_YIELD,
                fencing_epoch__lte=self.lease.grant.fencing_epoch,
            ).values_list("id", flat=True)
        )
        for chunk in MetricAttemptLedgerChunk.objects.filter(
            attempt_id__in=yielded
        ).order_by("attempt__generation", "part", "chunk_no"):
            if chunk.part != "cleanup_intent":
                entries[chunk.part].extend(chunk.payload)
        self.carried_yields = yielded
        if abort:
            self.mark_yields_carried()
        for attempt in MetricRefreshAttempt.objects.filter(
            project_id=self.lease.project_id,
            state__in=MetricRefreshAttempt.OPEN_STATES,
            fencing_epoch__lte=self.lease.grant.fencing_epoch,
        ):
            for chunk in attempt.ledger_chunks.order_by("part", "chunk_no"):
                # Output payload is never source truth for a replacement writer.
                if chunk.part != "cleanup_intent":
                    entries[chunk.part].extend(chunk.payload)
            if abort:
                MetricRefreshAttempt.abort(
                    attempt.id, reason="lease_takeover", **self.lease.check()
                )
        return entries

    def mark_yields_carried(self):
        """Record that the yielded attempts abort_stale returned were carried."""
        MetricRefreshAttempt.objects.filter(
            id__in=getattr(self, "carried_yields", ()), abort_reason=PASS_YIELD
        ).update(abort_reason=PASS_YIELD_CARRIED)
        self.carried_yields = []

    def yield_if_late(self, attempt):
        """Stop the pass cleanly while its lease is still valid.

        Called before each capture statement. With less than the soft margin
        left before the pass deadline, the attempt is aborted (its ledger is
        carried to the next pass by abort_stale), the project's capture budget
        drops to half of what this pass managed, and MetricPassYield ends the
        pass. Never a takeover of an open attempt, never a partial publication.
        """
        from tracer.services.derived_metrics.busy_guard import counts

        work = counts(self)
        left = self.lease.budget_seconds()
        if left is None or left >= pass_soft_margin_seconds():
            return
        done = work["captures"]
        with transaction.atomic():
            fence = self.lease.check()
            MetricRefreshAttempt.abort(attempt.id, reason=PASS_YIELD, **fence)
            state = MetricProjectRefresh.for_project(self.lease.project_id)
            # Counted work can exceed the plan after a recovery handoff (or
            # several published burst pages). Never learn a larger budget from
            # that overrun: min(configured, learned) would otherwise keep the
            # next failed plan identical forever.
            next_budget = max(1, min(capture_budget(state), done) // 2)
            MetricProjectRefresh.objects.filter(
                MetricProjectRefresh.lease_q(**fence), project_id=self.lease.project_id
            ).update(pass_capture_budget=next_budget)
        raise MetricPassYield()

    # -- checkpoints --------------------------------------------------------

    def compact(self):
        """Checkpoint the head; never copy a revoked base or an expired row.

        A head that holds rows past the retention cutoff is expired instead:
        that publishes a checkpoint too, and it revokes what it retires.
        """
        from tracer.services.derived_metrics.backfill import obsolete_versions
        from tracer.services.derived_metrics.compaction import HeadCopy

        head = MetricProjectRefresh.for_project(self.lease.project_id).head_manifest
        if head is not None and self._head_holds_expired_rows(head):
            from tracer.services.derived_metrics.retention import expire_project

            expire_project(self, retention_days=self.retention_days)
            return MetricProjectRefresh.for_project(
                self.lease.project_id
            ).head_manifest
        with serialized_project(self.lease.project_id):
            head = MetricProjectRefresh.objects.get(
                project_id=self.lease.project_id
            ).head_manifest
            if head is None:
                return None
            if head.revoked_at is not None:
                raise MetricStateConflict("expired base requires source rebuild")
            pending = head.published_by.source_ceilings.get("recovery_pending", False)
            handoff: dict[str, list] = {}
            if pending:
                for chunk in head.published_by.ledger_chunks.exclude(
                    part="cleanup_intent"
                ):
                    handoff.setdefault(chunk.part, []).extend(chunk.payload)
            attempt = self.begin(
                purpose="compaction",
                ceilings={"manifest": str(head.id), "recovery_pending": pending},
                ledger=handoff,
            )
            obsolete = obsolete_versions(self.lease.project_id, now=self.lease.clock())
        self.store.assert_visible(head)
        HeadCopy(self, head, omit=obsolete).freeze(attempt)
        self.seal(attempt, publication={"retire_versions": obsolete})
        manifest = self.stage_and_publish(attempt)
        # Never delete history from a transaction that might roll PG back.
        transaction.on_commit(self.collect_garbage)
        return manifest

    def _head_holds_expired_rows(self, head):
        """Whether the head holds a row past the physical retention cutoff."""
        from tracer.services.derived_metrics.retention import (
            head_cutoff,
            holds_rows_before,
        )

        cutoff = head_cutoff(self, head)
        return cutoff is not None and holds_rows_before(self, head, cutoff)

    def collect_garbage(self):
        """Collect PG reachability first; its durable outbox survives failures.

        B18 can retry the live-store portion of the queued history intent. We do
        not mark the multi-store request done or claim snapshot cleanup here.
        Tombstones in the current checkpoint are never selected for deletion.
        """
        from tracer.services.derived_metrics.backfill import discharge_omission_debts
        from tracer.services.derived_metrics.retention import (
            finish_pending_expiry,
            purge_by_scope,
        )

        head = MetricProjectRefresh.for_project(self.lease.project_id).head_manifest
        # The first complete publication may be a delta, not a checkpoint. It is
        # readable, but cannot authorize detaching history. Keep every PG root
        # until ordinary compaction supplies the existing GC prerequisite.
        intent = (
            collect_history(self.lease.project_id, now=self.lease.clock())
            if head is not None and head.checkpoint_attempt_id is not None
            else None
        )
        if intent is not None:
            purge_by_scope(self.store, intent)
        self.collect_unreachable_rows()
        self.scrub_orphans()
        # Unregistered attempts' rows are gone now, under ANY retention policy.
        discharge_omission_debts(self.lease.project_id, now=self.lease.clock())
        finish_pending_expiry(self)
        return intent

    def collect_unreachable_rows(self, *, limit=100):
        """Delete the stored rows of closed attempts no reader can reach.

        Every compaction leaves a full copy behind; collect_history removes it
        only with the attempt's PG row after ATTEMPT_LEDGER_RETENTION (7 days),
        so physical rows grew about 30x past logical rows at 10M. Selection is
        by PG reachability under the project lock (unreachable_closed_attempts);
        the DELETEs run outside it, and each attempt is marked collected once.
        A late INSERT of an aborted attempt is never readable and is reaped with
        its PG row by collect_history and scrub_orphans. Deleted rows are gone
        from every read at once; the scheduled metric cleanup (history_gc) merges
        the segments that held them. Returns the number of attempts collected.
        """
        now = self.lease.clock()
        ids = unreachable_closed_attempts(
            self.lease.project_id, now=now, grace=history_gc_grace(), limit=limit
        )
        if not ids:
            return 0
        params = {
            "gc_org": str(self.org_id),
            "gc_project": str(self.lease.project_id),
            "gc_attempts": tuple(str(i) for i in ids),
        }
        predicate = (
            "org_id = %(gc_org)s AND project_id = %(gc_project)s "
            "AND attempt_id IN %(gc_attempts)s"
        )
        for table in TABLES.values():
            if self.store.exists(table, predicate, params):
                self.store.delete(table, predicate, params)
        with serialized_project(self.lease.project_id):
            MetricRefreshAttempt.objects.filter(
                id__in=ids, rows_collected_at__isnull=True
            ).update(rows_collected_at=now)
        return len(ids)

    def scrub_orphans(self):
        """Reap late writes to attempts PG has already collected.

        A one-shot DELETE is insufficient: an old INSERT can arrive afterward.
        Repeating this maintenance pass also under unlimited retention makes
        those forever-excluded physical payloads collectible without retaining
        their informational ancestry. The project lock freezes both the registered
        attempts and allocation high-water; native mutations cannot touch a later
        allocation. B10 must schedule maintenance even on idle data.
        """
        with serialized_project(self.lease.project_id):
            registered = tuple(
                str(attempt)
                for attempt in MetricRefreshAttempt.objects.filter(project_id=self.lease.project_id)
                .exclude(abort_reason=MetricRefreshAttempt.GC_BLOCKED_HANDOFF)
                .values_list("id", flat=True)
            ) or (NIL_ID,)
            through = MetricProjectRefresh.objects.get(
                project_id=self.lease.project_id
            ).generation_high_water
        params = {
            "gc_org": str(self.org_id),
            "gc_project": str(self.lease.project_id),
            "gc_registered": registered,
            "gc_through": through,
        }
        predicate = (
            "org_id = %(gc_org)s AND project_id = %(gc_project)s "
            "AND generation <= %(gc_through)s AND attempt_id NOT IN %(gc_registered)s"
        )
        for table in TABLES.values():
            # An empty namespace needs no delete.
            # This is only a no-op optimization, never a drained-write proof:
            # late excluded inserts are still reaped on the next scheduled pass.
            if self.store.exists(table, predicate, params):
                self.store.delete(table, predicate, params)

    # -- one pass -----------------------------------------------------------

    def refresh(
        self,
        change,
        definitions,
        scope,
        *,
        start,
        end,
        as_of,
        settle_minutes=30,
        purpose="incremental",
        publication=None,
    ):
        """Never consume ambiguous discovery; retain only a nonidentifying flag."""
        try:
            return self._refresh(
                change,
                definitions,
                scope,
                start=start,
                end=end,
                as_of=as_of,
                settle_minutes=settle_minutes,
                purpose=purpose,
                publication=publication,
            )
        except MetricAdmissionUnproven:
            MetricProjectRefresh.objects.filter(
                project_id=self.lease.project_id
            ).update(
                pending_repair=True,
                pending_expiry=True,
                last_error_code=MetricAdmissionUnproven.code,
            )
            raise

    def _refresh(
        self,
        change,
        definitions,
        scope,
        *,
        start,
        end,
        as_of,
        settle_minutes=30,
        purpose="incremental",
        publication=None,
    ):
        """Compile one change batch into one complete, durable refresh plan."""
        # A discovery batch is valid only for the lease epoch that read it.
        # Project/organization erasure invalidates that lease even without a head
        # or an open attempt. Never inspect/transfer cached private recovery first.
        self.lease.check()
        definitions = self._checked_definitions(change, definitions, scope, purpose)
        self._compact_when_due()
        with serialized_project(self.lease.project_id):
            self.lease.check()
            head = MetricProjectRefresh.for_project(self.lease.project_id).head_manifest
            self._require_live_definitions(definitions)
            prior = self.abort_stale()
            attempt = self._begin_pass(change, definitions, head, prior, purpose, as_of)
            # Preserve the complete preimage and dirty keys of a failed pass: a
            # deleted source has no other nominee.
            for part, entries in prior.items():
                if part != "cleanup_intent" and entries:
                    self.append(attempt, part, entries)
        from tracer.services.derived_metrics.retention import head_cutoff

        # Read after begin() recorded the policy: one shortened in between only
        # makes this cutoff stricter, and publication refuses the plan.
        cutoff = head_cutoff(self, head)
        dependencies = {d.key: d for d in self._recovered(prior, scope)}
        dependencies.update({d.key: d for d in change.dependencies})
        units = {u.unit_id for u in change.units if u.level == "conversation"}
        units.update(d.canonical_session_id for d in dependencies.values())
        units.update(
            str(entry["unit_id"])
            for part in ("dirty_before", "dirty_after", "vanished")
            for entry in prior[part]
            if entry.get("unit_id") and entry.get("level") != "span"
        )
        units.discard("")
        if len(units) > MAX_PASS_UNITS:
            raise ValueError("replacement dirty set exceeds pass cap")
        from tracer.services.derived_metrics.busy_guard import counts

        self._busy_span_start = getattr(self, "pass_span_captures", 0)
        counts(self, owners=len(units), definitions=definitions)
        window = {"start": start, "end": end, "as_of": as_of}
        spans = [d for d in definitions if d.level == "span"]
        if spans:
            quarters = self._span_quarters(
                attempt, change, head, dependencies, prior, cutoff
            )
            for definition in spans:
                self._freeze_span_field(
                    attempt, head, definition, scope, quarters, cutoff, as_of
                )
        conversations = [d for d in definitions if d.level != "span"]
        if conversations and units:
            dependencies.update(
                self._freeze_conversations(
                    attempt,
                    head,
                    conversations,
                    scope,
                    units,
                    cutoff,
                    settle_minutes=settle_minutes,
                    **window,
                )
            )
        self.freeze(
            attempt,
            SOURCE_DEPENDENCIES,
            (
                d.payload()
                for d in dependencies.values()
                if cutoff is None or d.unit_start >= cutoff
            ),
        )
        self.seal(attempt, cursors=dict(change.cursor_updates), publication=publication)
        return self.stage_and_publish(attempt)

    def _checked_definitions(self, change, definitions, scope, purpose):
        if (
            self.workspace_id is None
            or str(scope.project) != str(self.lease.project_id)
            or str(scope.organization) != str(self.org_id)
            or str(scope.workspace) != str(self.workspace_id)
        ):
            raise MetricStateConflict("refresh scope mismatch")
        if len(change.units) > MAX_PASS_UNITS:
            raise ValueError("metric refresh pass exceeds candidate cap")
        if any(unit.level not in {"conversation", "span"} for unit in change.units):
            raise ValueError("trace metric refresh is disabled")
        if purpose not in {"incremental", "backfill", "repair"}:
            raise ValueError("invalid refresh purpose")
        if self.retention_days is None:
            raise MetricStateConflict(
                "refresh requires current organization retention policy"
            )
        from tracer.services.derived_metrics.backfill import working_definitions
        from tracer.services.derived_metrics.spec import require_computable

        # Native jobs bypass HTTP admission.
        for definition in definitions:
            require_computable(definition)
        definitions = working_definitions(self.lease.project_id, definitions)
        for definition in definitions:
            require_computable(definition)
        if any(d.level not in {"conversation", "user", "span"} for d in definitions):
            raise ValueError("trace metric refresh is disabled")
        return definitions

    def _compact_when_due(self):
        from tracer.services.derived_metrics.backfill import pending_omissions

        project_id, now = self.lease.project_id, self.lease.clock()
        head = MetricProjectRefresh.for_project(project_id).head_manifest
        if head is not None and head.revoked_at is None:
            limit = self.deltas_before_compaction or deltas_before_compaction()
            if len(head.delta_attempt_ids) >= limit or pending_omissions(
                project_id, now=now
            ):
                self.compact()

    def _require_live_definitions(self, definitions):
        from tracer.models.derived_metric import DerivedMetricVersion

        ids = {d.id for d in definitions}
        live = DerivedMetricVersion.objects.filter(
            id__in=ids,
            metric__project_id=self.lease.project_id,
            metric__organization_id=self.org_id,
            metric__deleted=False,
            pins_revoked_at__isnull=True,
        ).values_list("id", flat=True)
        if ids != set(live):
            raise MetricStateConflict(
                "refresh definition is expired or outside project"
            )

    def _begin_pass(self, change, definitions, head, prior, purpose, as_of):
        recovery = head is not None and head.published_by.source_ceilings.get(
            "recovery_pending"
        )
        return self.begin(
            purpose=purpose,
            ceilings={
                "as_of": as_of,
                # Private keysets belong only to the purgeable publication
                # ledger, never the immutable attempt/audit metadata.
                "cursor_updates": {
                    key: value
                    for key, value in change.cursor_updates.items()
                    if key != "reconciliation_cursor"
                },
                "consumes_recovery": str(head.id) if recovery else None,
            },
            versions=[
                {
                    "id": d.id,
                    "metric_id": d.metric_id,
                    "version": d.version,
                    "definition_hash": d.definition_hash,
                    "level": d.level,
                }
                for d in definitions
            ],
            ledger={
                "membership_preimage": [
                    asdict(d) for d in (*change.prior_dependencies, *change.dependencies)
                ]
            },
        )

    def _recovered(self, prior, scope):
        """Current membership of a failed pass's sources, deleted ones included."""
        entries = {
            SourceKey(entry["trace_id"], entry["span_id"]): entry
            for entry in prior["membership_preimage"]
            if entry.get("trace_id") and entry.get("span_id")
        }
        current = latest_membership(self.store, scope, entries)
        fields = Dependency.__dataclass_fields__.keys() - {"is_deleted"}
        for key, entry in entries.items():
            if key in current:
                yield current[key]
            elif fields <= entry.keys():
                values = {name: entry[name] for name in fields}
                values["unit_start"] = utc(
                    datetime.fromisoformat(str(entry["unit_start"]))
                )
                yield Dependency(**values, is_deleted=True)

    def _committed(self, table, head, **kwargs):
        return read_keys(
            self.store,
            table,
            head,
            org_id=self.org_id,
            project_id=self.lease.project_id,
            **kwargs,
        )

    # -- spans --------------------------------------------------------------

    def _span_quarters(self, attempt, change, head, dependencies, prior, cutoff):
        """Quarters with a changed span: where it is, and where it was."""
        keys = {(d.trace_id, d.span_id) for d in dependencies.values()}
        keys.update(
            parse_span_identity(unit.unit_id)
            for unit in change.units
            if unit.level == "span"
        )
        starts = {
            d.unit_start for d in (*dependencies.values(), *change.prior_dependencies)
        }
        starts.update(
            d.unit_start
            for d in latest_membership(
                self.store,
                Scope(self.org_id, self.workspace_id, self.lease.project_id),
                {SourceKey(*key) for key in keys} - dependencies.keys(),
            ).values()
        )
        # A span captured with its whole quarter may have no dependency row.
        starts.update(
            row["unit_start"]
            for row in self._committed(
                FIELD_VALUES,
                head,
                fixed={"level": ("span",)},
                columns="unit_id",
                values=[span_identity(*key) for key in sorted(keys)],
                projection=("unit_start",),
            )
        )
        quarters = {quarter(start) for start in starts}
        quarters.update(
            utc(datetime.fromisoformat(str(entry["bucket_start"])))
            for entry in prior["dirty_after"]
            if entry.get("level") == "span" and entry.get("bucket_start")
        )
        if cutoff is not None:
            quarters = {at for at in quarters if at + QUARTER > cutoff}
        self.append(
            attempt,
            "dirty_after",
            [{"level": "span", "bucket_start": at} for at in sorted(quarters)],
        )
        return sorted(quarters)

    def _freeze_span_field(
        self, attempt, head, definition, scope, quarters, cutoff, as_of
    ):
        """Replace whole quarters of one span field, and their buckets.

        Every live span of a dirty quarter is captured, so the captured rows are
        the quarter's complete population and give its bucket directly.
        """
        from tracer.services.derived_metrics.backfill import forward_coverage_start

        coverage = forward_coverage_start(definition)
        floor = max((at for at in (cutoff, coverage) if at is not None), default=None)
        seen: set[str] = set()
        former: dict[str, dict] = {}
        for first, last in quarter_runs(quarters):
            starts = [at for at in quarters if first <= at < last]
            begin = first if floor is None else max(first, floor)
            parts: list[dict] = []
            if begin < last:
                self.yield_if_late(attempt)
                for page in span_field_pages(
                    self.store, definition, scope, start=begin, end=last, as_of=as_of
                ):
                    self._freeze_fields(attempt, definition, page)
                    seen.update(row["unit_id"] for row in page)
                    parts = merge_buckets([*parts, *live_parts(definition, page)])
                self.pass_span_captures = getattr(self, "pass_span_captures", 0) + 1
            for page in field_window_pages(
                self.store,
                head,
                org_id=self.org_id,
                project_id=self.lease.project_id,
                field_id=definition.metric_id,
                field_version=definition.version,
                bucket_starts=starts,
            ):
                former.update(
                    (row["unit_id"], row) for row in page if not row["row_deleted"]
                )
            self._freeze_buckets(attempt, head, definition, starts, parts)
        # Decided after the last run: a span that moved is gone from one quarter
        # and present in another, and must not be retired by the first.
        self._freeze_fields(
            attempt,
            definition,
            [tombstone(row) for unit, row in former.items() if unit not in seen],
        )

    def _freeze_fields(self, attempt, definition, rows):
        field = {
            "field_id": definition.metric_id,
            "field_version": definition.version,
        }
        self.freeze(attempt, FIELD_VALUES, ({**row, **field} for row in rows))

    def _freeze_buckets(self, attempt, head, definition, quarters, parts):
        """Replace the buckets of ``quarters`` by the complete ``parts``."""
        old = []
        for offset in range(0, len(quarters), MAX_KEY_IN_ITEMS - 2):
            old.extend(
                read_committed(
                    self.store,
                    BUCKET_TOTALS,
                    head,
                    org_id=self.org_id,
                    project_id=self.lease.project_id,
                    key_in={
                        "metric_id": (definition.metric_id,),
                        "metric_version": (definition.version,),
                        "bucket_start": tuple(
                            quarters[offset : offset + MAX_KEY_IN_ITEMS - 2]
                        ),
                    },
                    where="row_deleted = 0",
                )
            )
        metric = {
            "metric_id": definition.metric_id,
            "metric_version": definition.version,
        }
        self.freeze(
            attempt,
            BUCKET_TOTALS,
            ({**row, **metric} for row in replacement_rows(fold_parts(parts), old)),
        )

    # -- conversations ------------------------------------------------------

    def _freeze_conversations(
        self,
        attempt,
        head,
        definitions,
        scope,
        units,
        cutoff,
        *,
        settle_minutes,
        start,
        end,
        as_of,
    ):
        """Recompute whole conversations for every definition that stores them.

        Returns the membership of every span that was read: discovery only
        nominates, and each member of a published value needs its dependency in
        the same publication.
        """
        from tracer.services.derived_metrics.busy_guard import counts

        drafts: dict = {d.id: [] for d in definitions}
        dirty: dict = {d.id: set() for d in definitions}
        dependencies: dict[SourceKey, Dependency] = {}
        for batch in capture_batches(self.store, scope, units):
            self.yield_if_late(attempt)
            capture = ConversationCapture(
                self.store,
                scope,
                batch,
                definitions,
                start=start,
                end=end,
                as_of=as_of,
                settle_minutes=settle_minutes,
            )
            self.pass_captures = getattr(self, "pass_captures", 0) + len(definitions)
            counts(self)
            for member in capture.members:
                dependencies[SourceKey(member.trace_id, member.span_id)] = Dependency(
                    **vars(member)
                )
            if len(dependencies) > MAX_CAPTURE_DEPENDENCIES:
                raise MetricStateConflict("metric publication dependency cap exceeded")
            domain = sorted({*batch, *capture.units})
            states = self._committed_states(head, domain)
            floors = {unit: state.last_arrival_ns for unit, state in states.items()}
            proof = _AnchorProof(self, head, capture, domain)
            outcomes: dict[str, list[dict]] = {}
            for definition in definitions:
                previous = {
                    row["unit_id"]: row
                    for row in self._committed(
                        FIELD_VALUES,
                        head,
                        fixed={
                            "field_id": (definition.metric_id,),
                            "field_version": (definition.version,),
                            "level": ("conversation",),
                        },
                        columns="unit_id",
                        values=domain,
                    )
                }
                rows = capture.rows(
                    definition, previous=previous, arrival_floor=floors
                )
                rows = list(self._admitted(definition, rows, previous, cutoff, proof))
                self._freeze_fields(attempt, definition, rows)
                drafts[definition.id].extend(rows)
                self._note_dirty(attempt, dirty[definition.id], previous, rows)
                for row in rows:
                    outcomes.setdefault(row["unit_id"], []).append(row)
            self.freeze(
                attempt,
                UNIT_STATE,
                lifecycle_rows(
                    outcomes, states, as_of=as_of, settle_minutes=settle_minutes
                ),
            )
        for definition in definitions:
            if definition.level == "user":
                continue
            quarters = sorted(
                at
                for at in dirty[definition.id]
                if cutoff is None or at + QUARTER > cutoff
            )
            stamped = [
                {
                    **row,
                    "field_id": definition.metric_id,
                    "field_version": definition.version,
                    FIELD_VALUES.version_column: order,
                }
                for order, row in enumerate(drafts.pop(definition.id))
            ]
            overlay = Overlay.of(FIELD_VALUES, stamped)
            for offset in range(0, len(quarters), QUARTERS_PER_FOLD):
                window = quarters[offset : offset + QUARTERS_PER_FOLD]
                parts: list[dict] = []
                for page in field_window_pages(
                    self.store,
                    head,
                    org_id=self.org_id,
                    project_id=self.lease.project_id,
                    field_id=definition.metric_id,
                    field_version=definition.version,
                    bucket_starts=window,
                    overlay=overlay,
                ):
                    self.lease.keepalive()
                    if cutoff is not None:
                        page = [row for row in page if row["unit_start"] >= cutoff]
                    parts = merge_buckets([*parts, *live_parts(definition, page)])
                self._freeze_buckets(attempt, head, definition, window, parts)
        return dependencies

    def _committed_states(self, head, unit_ids) -> dict[str, UnitState]:
        from tracer.services.derived_metrics.changes import UnitKey

        states = committed_unit_states(
            self.store,
            head,
            org_id=self.org_id,
            project_id=self.lease.project_id,
            keys=[UnitKey("conversation", unit) for unit in unit_ids],
        )
        return {key.unit_id: state for key, state in states.items()}

    def _admitted(self, definition, rows, previous, cutoff, proof):
        """The rows this definition may publish.

        A unit outside retention or coverage has no value: one that a committed
        head still holds is retired, any other is left out. Its committed start
        counts as well: spans that were pruned from the source can make an old
        conversation look young.
        """
        from tracer.services.derived_metrics.backfill import forward_coverage_start

        coverage = forward_coverage_start(definition)
        for row in rows:
            old = previous.get(row["unit_id"])
            held = old is not None and not old["row_deleted"]
            start = min(row["unit_start"], old["unit_start"]) if held else row["unit_start"]
            outside = (cutoff is not None and start < cutoff) or (
                coverage is not None and row["unit_start"] < coverage
            )
            if row["row_deleted"] or outside:
                if held:
                    yield tombstone({**old, "last_arrival_ns": row["last_arrival_ns"]})
                continue
            if not held:
                proof.require(row)
            yield row

    def _note_dirty(self, attempt, quarters, previous, rows):
        before = [
            {"unit_id": row["unit_id"], "bucket_start": row["bucket_start"]}
            for row in previous.values()
            if not row["row_deleted"]
        ]
        after = [
            {"unit_id": row["unit_id"], "bucket_start": row["bucket_start"]}
            for row in rows
            if not row["row_deleted"]
        ]
        self.append(attempt, "dirty_before", before)
        self.append(attempt, "dirty_after", after)
        quarters.update(entry["bucket_start"] for entry in (*before, *after))




class _AnchorProof:
    """Whether a unit without a committed value may be new.

    Once a purge has retired published evidence, a conversation with no value
    can be that evidence reappearing: the source lost its old spans and the rest
    looks like a young conversation. It is admitted when another version holds
    it with the same start, or when every span of it arrived after the purge.
    """

    def __init__(self, writer, head, capture, domain):
        self.capture = capture
        self.required = admission_requires_proof(head)
        self.anchors: set[tuple[str, datetime]] = set()
        if not self.required:
            return
        purged_at = head.published_by.source_ceilings.get("retention_floor_at")
        self.purged_ns = (
            to_ns(datetime.fromisoformat(str(purged_at))) if purged_at else None
        )
        self.anchors = {
            (row["unit_id"], row["unit_start"])
            for row in writer._committed(
                FIELD_VALUES,
                head,
                fixed={"level": ("conversation",)},
                columns="unit_id",
                values=domain,
                projection=("unit_id", "unit_start", "row_deleted"),
            )
            if not row["row_deleted"]
        }
        self.arrivals: dict[str, int] = {}
        for span in capture.spans.values():
            held = self.arrivals.get(span.session_id, span.arrival_ns)
            self.arrivals[span.session_id] = min(held, span.arrival_ns)

    def require(self, row):
        unit = row["unit_id"]
        if not self.required or (unit, row["unit_start"]) in self.anchors:
            return
        first = self.arrivals.get(unit)
        if self.purged_ns is None or first is None or first <= self.purged_ns:
            raise MetricAdmissionUnproven("metric_admission_unproven")


def quarter_runs(quarters: Iterable[datetime]) -> list[tuple[datetime, datetime]]:
    """Coalesce sorted quarter starts into half-open windows of adjacent ones."""
    runs: list[tuple[datetime, datetime]] = []
    for at in quarters:
        if runs and runs[-1][1] == at and at - runs[-1][0] < MAX_RUN_QUARTERS * QUARTER:
            runs[-1] = (runs[-1][0], at + QUARTER)
        else:
            runs.append((at, at + QUARTER))
    return runs


def tombstone(row: Mapping) -> dict:
    """The row that retires a committed one: its key and anchor, no evidence."""
    return {
        **row,
        "session_id": "",
        "user_id": "",
        "settled_at": None,
        "status": "no_value",
        "no_value_reason": "",
        "value_bool": None,
        "value_number": None,
        "value_text": None,
        "part_n": None,
        "part_d": None,
        "inputs": {},
        "inputs_bool": {},
        "inputs_text": {},
        "sample_probability": None,
        "sampling_scope": "",
        "sampling_stratum": "",
        "sampling_design": "",
        "population_size": None,
        "invalid_probability": 0,
        "group_key": "",
        "row_deleted": 1,
    }


def lifecycle_rows(outcomes, states, *, as_of, settle_minutes):
    """Queue rows of the recomputed conversations.

    A conversation stays queued while any definition still holds it open. A
    settled row is a queue tombstone, not a deleted conversation.
    """
    for unit in sorted(outcomes):
        rows = outcomes[unit]
        state = states.get(unit)
        arrival = max(row["last_arrival_ns"] for row in rows)
        still_open = any(
            not row["row_deleted"] and row["status"] == "open" for row in rows
        )
        yield {
            "level": "conversation",
            "unit_id": unit,
            "last_arrival_ns": arrival,
            "first_seen": state.first_seen if state else utc(as_of),
            "reopened": int(
                state is not None
                and (state.reopened or (state.is_deleted and still_open))
            ),
            "row_deleted": int(not still_open),
            "due_at": from_ns(arrival) + timedelta(minutes=settle_minutes),
        }


# -- a head of another store -------------------------------------------------


def adopt_store(lease, store) -> bool:
    """Start a project over when its head was published to another store.

    A head names attempts, not rows: after the store is replaced, its receipts
    fail and no pass could publish on top of it. The definitions stay active and
    a full sweep computes them again. Until it completes, the arrival watermarks
    stay at zero, so reads answer "not calculated yet" and never a partial value.

    Obligations to delete rows from the old store cannot be met here. They are
    closed as belonging to a retired store, with no claim that it was erased.
    Returns whether the project was reset.
    """
    from tracer.models.derived_metric import MetricErasureRequest, MetricGenerationPin
    from tracer.services.derived_metrics.backfill import queue_bulk_change
    from tracer.services.derived_metrics.deletion_protocol import revoke_generations

    project_id, shard = lease.project_id, store.identity()
    with serialized_project(project_id):
        lease.check()
        head = MetricProjectRefresh.for_project(project_id).head_manifest
        foreign = MetricErasureRequest.objects.filter(
            project_key=project_id, store_payload__has_key="shard"
        ).exclude(Q(store_payload__shard=shard) | Q(status="done"))
        moved = head is not None and head.visibility_receipts.get("shard") != shard
        if not moved and not foreign.exists():
            return False
        now = lease.clock()
        foreign.update(
            status="done",
            completed_at=now,
            receipts={"retired_store": {"erasure_performed": False}},
        )
        if not moved:
            return False
        revoke_generations(
            project_id, reason=MetricGenerationPin.Invalidation.VERSION_RETIRED, now=now
        )
        MetricProjectRefresh.objects.filter(project_id=project_id).update(
            head_manifest=None,
            pending_expiry=False,
            next_due_at=now,
            incremental_last_success_at=None,
            **dict.fromkeys(MetricProjectRefresh.MONOTONE_FIELDS, 0),
        )
        queue_bulk_change(project_id, now=now)
    logger.warning("metric_store_replaced", project_id=str(project_id))
    return True
