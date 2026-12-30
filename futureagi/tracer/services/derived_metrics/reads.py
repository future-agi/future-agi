"""Committed metric reads. Never read a draft, raw source, or frozen run as a KPI.

A request owns one definition/manifest pin across current, previous and evidence
queries. Replacement collapse precedes deletion predicates. TrajectDB returns the
committed rows and the estimators run here (parts.py, buckets.py).
"""

import heapq
import json
import math
from collections.abc import Sequence
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.db.models import Q
from django.utils import timezone
from django.utils.module_loading import import_string

from tracer.models.derived_metric import (
    DerivedMetricVersion,
    MetricProjectRefresh,
    MetricRefreshAttempt,
)
from tracer.services.derived_metrics.bounded_reads import (
    READ_PAGE_BYTES,
    committed_pages,
    read_committed,
)
from tracer.services.derived_metrics.buckets import (
    OTHER_GROUP,
    SKETCH_KINDS,
    combine_definition,
)
from tracer.services.derived_metrics.errors import MetricInputError
from tracer.services.derived_metrics.feature_flag import metrics_enabled
from tracer.services.derived_metrics.parts import merge_parts
from tracer.services.derived_metrics.publication import MetricStore, pinned_read
from tracer.services.derived_metrics.queries import MIXED
from tracer.services.derived_metrics.retention import expired_cell, retention_cutoff
from tracer.services.derived_metrics.sampling import usable_probability
from tracer.services.derived_metrics.service import MetricUnavailableError, shape_result
from tracer.services.derived_metrics.spec import require_computable
from tracer.services.derived_metrics.storage import BUCKET_TOTALS, FIELD_VALUES
from tracer.services.derived_metrics.unit_reads import field_recipe

QUARTER = timedelta(minutes=15)
MAX_OPEN_BUCKETS = 4096
# Wall clock of one statement of an interactive read.
READ_SECONDS = 30
# A bucket row carries its statistics (and a sketch) as text.
BUCKET_PAGE_ROWS = 2_000
NOUNS = {
    "conversation": "conversations",
    "span": "spans",
    "trace": "traces",
    "user": "users",
}
CONTEXTS = {"conversation": "sessions", "span": "spans", "trace": "traces"}
CURSOR_SALT = "metric-drivers-v1"


def effective_window(start, end):
    """Floor both instants in UTC, never bucket in the caller's offset zone."""
    if start.tzinfo is None or end.tzinfo is None:
        raise MetricInputError({"window": "Use timezone-aware instants."})
    if not start < end or end - start > timedelta(days=90) or end > timezone.now():
        raise MetricInputError({"window": "Use a closed window of at most 90 days."})

    def floor(value):
        value = value.astimezone(UTC)
        return value.replace(minute=value.minute // 15 * 15, second=0, microsecond=0)

    start, end = floor(start), floor(end)
    if start == end:
        raise MetricInputError(
            {"window": "Choose a window spanning at least one 15-minute bucket."}
        )
    return {
        "window_start": start,
        "window_end": end,
        "rounding": "Rounded to 15 minutes",
    }


def require_materialized(definition):
    require_computable(definition)
    if definition.level == "user":
        raise MetricUnavailableError(
            "user_reads_unavailable",
            "User metrics are on demand; the user-level reader is not available.",
            value_mode="on_demand",
        )


class MetricReadStore(MetricStore):
    """Bound the time and the reply of each statement of an interactive read."""

    def __init__(self, client=None, **kwargs):
        kwargs.setdefault("statement_seconds", READ_SECONDS)
        super().__init__(client, **kwargs)

    def execute(
        self, sql, params=None, *, max_response_bytes=READ_PAGE_BYTES, query_id=None
    ):
        return super().execute(
            sql, params, max_response_bytes=max_response_bytes, query_id=query_id
        )


@contextmanager
def read_store():
    """This process's read-only client; it refuses writes before sending them."""
    from tracer.services.trajectdb import get_trajectdb_client

    yield MetricReadStore(get_trajectdb_client("reader"))


def _check_metric(metric):
    if not metrics_enabled(org=metric.organization_id, project=metric.project_id):
        raise MetricUnavailableError("metrics_disabled", "Metrics are not enabled.")
    project = metric.project
    if (
        metric.deleted
        or project.deleted
        or metric.organization_id != project.organization_id
        or metric.workspace_id != project.workspace_id
    ):
        raise MetricUnavailableError(
            message="Metric project scope is no longer available."
        )


def forward_definition_published(manifest, definition):
    """Whether this pinned head actually computed an active forward version.

    A forward-only version normally activates atomically with its first
    computing publication. This second guard also handles older persisted
    versions that were activated before that publication: a project head from
    before activation contains neither its values nor proof they are empty.
    """
    if (
        getattr(definition, "history_mode", None)
        != DerivedMetricVersion.HistoryMode.FORWARD
    ):
        return True
    if manifest is None:
        return False
    attempt = manifest.published_by
    prepared = {
        str(item.get("id"))
        for item in (getattr(attempt, "metric_versions", None) or ())
        if isinstance(item, dict) and item.get("id") is not None
    }
    if str(definition.id) in prepared:
        return True
    activated = getattr(definition, "activated_at", None)
    committed = getattr(attempt, "committed_at", None)
    return bool(activated and committed and committed >= activated)


def require_forward_definition_published(manifest, definition):
    if not forward_definition_published(manifest, definition):
        raise MetricUnavailableError(
            "metric_recalculating",
            "This forward-only definition is waiting for its first calculation.",
        )


@contextmanager
def metric_read(metric, *, store=None):
    _check_metric(metric)
    active = metric.active_version
    if active is not None:
        require_materialized(active)
    if (
        active is None
        or active.history_mode == DerivedMetricVersion.HistoryMode.FORWARD
    ):
        state = (
            MetricProjectRefresh.objects.filter(project_id=metric.project_id)
            .values_list("head_manifest_id", "paused_reason")
            .first()
        )
        # head_manifest is a nullable FK; the stubs type its _id as non-null.
        if state == (None, "too_large"):  # type: ignore[comparison-overlap]
            raise MetricUnavailableError(
                "window_not_calculated_yet",
                "Metrics are paused because this project exceeds the size limit. No values have been calculated.",
                reason="too_large",
            )
        if active is None:
            raise MetricUnavailableError(
                "metric_recalculating",
                "No completed active definition is available yet.",
            )
        if not state or state[0] is None:
            require_forward_definition_published(None, active)
    with nullcontext(store) if store is not None else read_store() as connection:
        with pinned_read(connection, metric.project_id, metric_id=metric.id) as (
            manifest,
            definition,
        ):
            if definition is None or definition.metric_id != metric.id:
                raise MetricUnavailableError(
                    message="The committed definition is unavailable."
                )
            require_materialized(definition)
            require_forward_definition_published(manifest, definition)
            yield connection, manifest, definition


def _floor15(value):
    value = value.astimezone(UTC)
    return value.replace(minute=value.minute // 15 * 15, second=0, microsecond=0)


def cut_terms(manifest, definition):
    """(calculated, settled) 15-minute bounds of every supported version's pinned head.

    calculated: the lesser of the consumed watermark and a pending burst
    sweep's floor (a head pinned before the current one also bounds by its own
    frozen watermark), floored to its bucket. Nothing starting at or after it
    is in these values. settled: the same less the settle interval (a span,
    once ended, settles at once): a unit first arriving within it may not have
    arrived yet, so its bucket cannot be final either.
    """
    if manifest is None:
        return None
    from tracer.services.derived_metrics.changes import from_ns

    state = (
        MetricProjectRefresh.objects.filter(project_id=manifest.project_id)
        .values(
            "head_manifest_id",
            "watermark_ns",
            "pending_repair",
            "reconciliation_cursor",
            "settle_minutes",
        )
        .first()
    )
    if state is None:
        raise MetricUnavailableError(message="Metric refresh state is unavailable.")
    watermarks = [state["watermark_ns"]]
    if state["head_manifest_id"] != manifest.id:
        frozen = (
            manifest.published_by.source_ceilings.get("cursor_updates") or {}
        ).get("watermark_ns")
        if frozen is None:
            frozen = manifest.published_by.source_ceilings.get("read_watermark_ns")
        # Old checkpoints without a frozen cut cannot prove fresh coverage.
        # Never substitute a newer head's watermark for this pinned value.
        watermarks.append(int(frozen) if frozen is not None else 0)
    through = from_ns(min(watermarks))
    cursor = state["reconciliation_cursor"] or {}
    if state["pending_repair"] and cursor.get("floor"):
        floor = datetime.fromisoformat(str(cursor["floor"]))
        through = min(through, floor if floor.tzinfo else floor.replace(tzinfo=UTC))
    settle = (
        0 if getattr(definition, "level", None) == "span" else state["settle_minutes"]
    )
    return _floor15(through), _floor15(through - timedelta(minutes=settle))


def _paused(manifest):
    """Stable capacity reason for this pinned manifest's project, or empty."""
    from tracer.models.derived_metric import MetricReadManifest

    return (
        isinstance(manifest, MetricReadManifest)
        and MetricProjectRefresh.objects.filter(project_id=manifest.project_id)
        .values_list("paused_reason", flat=True)
        .first()
    )


def calculated_through(manifest, definition):
    """The calculated 15-minute bound of this pinned publication."""
    terms = cut_terms(manifest, definition)
    return None if terms is None else terms[0]


def open_buckets(store, metric, definition, manifest, start, end):
    """Buckets in [start, end) that hold a unit refresh still keeps open.

    Refresh keeps a unit open, and out of every total, until settle_minutes
    after its LAST arrival, however long ago it started. Only the committed
    units say which: a bucket holding one is not final. A closed, deleted or
    moved winner suppresses an older open revision.
    """
    opened: dict[datetime, int] = {}
    for page in committed_pages(
        store,
        FIELD_VALUES,
        manifest,
        org_id=metric.organization_id,
        project_id=metric.project_id,
        where="bucket_start >= %(open_start)s AND bucket_start < %(open_end)s "
        "AND status = 'open' AND row_deleted = 0",
        params={"open_start": start, "open_end": end},
        key_in={
            "field_id": (definition.metric_id,),
            "field_version": (definition.version,),
            "level": (definition.level,),
        },
        columns=("bucket_start",),
    ):
        for row in page:
            opened[row["bucket_start"]] = opened.get(row["bucket_start"], 0) + 1
        if len(opened) > MAX_OPEN_BUCKETS:
            raise MetricUnavailableError(
                "metric_finality_unavailable",
                "Too many unsettled buckets for this read. Choose a shorter window.",
            )
    return opened


class Finality:
    """Which 15-minute buckets of a history or forward window are final.

    A bucket is final only if it ends at or before ``settled`` and holds no
    unit refresh still keeps open; ``opened`` maps each bucket holding open
    units to their count. One long-open unit holds only its own bucket.
    """

    def __init__(self, calculated, settled, opened, paused=False):
        self.calculated, self.settled, self.opened = calculated, settled, opened
        # A paused project (size_cap) calculates nothing past ``calculated``.
        self.paused = paused

    @property
    def uncalculated(self):
        """Why a bucket past ``calculated`` has no value."""
        return "too_large" if self.paused is True else (self.paused or "not_calculated")

    def final(self, bucket):
        return bucket + QUARTER <= self.settled and bucket not in self.opened

    @staticmethod
    def buckets(window):
        at = window["window_start"]
        while at < window["window_end"]:
            yield at
            at += QUARTER

    def nonfinal(self, window):
        # Finality has only two exceptions to the settled prefix: the bounded
        # open-bucket map and the unsettled tail. Do not walk every already-final
        # quarter (repeatedly for KPI, disclosures and each trend point).
        start, end = window["window_start"], window["window_end"]
        tail = start + max(0, (self.settled - start) // QUARTER) * QUARTER
        opened = sorted(
            bucket
            for bucket in self.opened
            if start <= bucket < min(end, tail)
            and (bucket - start) % QUARTER == timedelta(0)
        )
        return opened + list(self.buckets({"window_start": tail, "window_end": end}))

    def complete_through(self, window):
        """End of the window's contiguous final prefix."""
        nonfinal = self.nonfinal(window)
        return nonfinal[0] if nonfinal else window["window_end"]

    def reason(self, window):
        return (
            self.uncalculated
            if window["window_start"] >= self.calculated
            else "settling"
        )

    def disclosure(self, window):
        nonfinal = self.nonfinal(window)
        return {
            "complete_through": nonfinal[0] if nonfinal else window["window_end"],
            "partial": bool(nonfinal),
            "nonfinal_buckets": len(nonfinal),
            "open_units": sum(
                units
                for bucket, units in self.opened.items()
                if window["window_start"] <= bucket < window["window_end"]
            ),
        }


def read_finality(store, metric, definition, manifest, window, *, include_start=None):
    """Finality of a pinned window, including history-mode windows.

    Without ``store`` only the calculated and settle bounds apply.
    """
    terms = cut_terms(manifest, definition)
    if terms is None:
        return None
    calculated, settled = terms
    end = min(window["window_end"], settled)
    opened = {}
    start = window["window_start"]
    if include_start is not None:
        start = min(start, include_start)
    if store is not None and start < end:
        opened = open_buckets(store, metric, definition, manifest, start, end)
    return Finality(calculated, settled, opened, paused=_paused(manifest))


def provenance(manifest, definition, through=None):
    floor = manifest.published_by.source_ceilings.get("retention_floor")
    return {
        "manifest_id": manifest.id,
        "generation": manifest.generation,
        "version_id": definition.id,
        "version": definition.version,
        "definition_hash": definition.definition_hash,
        "updated_at": manifest.published_by.committed_at,
        "backfill_days_done": definition.backfill_days_done,
        "backfill_days_total": definition.backfill_days_total,
        "history_mode": definition.history_mode,
        "coverage_start": definition.coverage_start,
        "calculated_through": through,
        **({"retention_floor": floor} if floor else {}),
        "retention_policy": "follow_source",
    }


def bucket_pages(store, metric, definition, manifest, window):
    """The window's committed bucket parts, in key order."""
    return committed_pages(
        store,
        BUCKET_TOTALS,
        manifest,
        org_id=metric.organization_id,
        project_id=metric.project_id,
        key_in={"metric_id": (metric.id,), "metric_version": (definition.version,)},
        key_range=(window["window_start"] - QUARTER, window["window_end"] - QUARTER),
        where="row_deleted = 0 AND workspace_id = %(read_workspace)s",
        params={"read_workspace": str(metric.workspace_id)},
        page_rows=BUCKET_PAGE_ROWS,
    )


def window_parts(
    store,
    metric,
    definition,
    manifest,
    window,
    *,
    exclude=(),
    label=lambda part: "",
):
    """The window's committed bucket parts, merged per (label, scope, stratum).

    Tombstones win their key before they are dropped. ``label`` groups the read
    and becomes the ``group_key``; it never changes which rows collapse. Pages
    are merged as they arrive, so memory follows the groups, not the buckets.
    ``exclude`` are the non-final buckets, which never enter a final value.
    """
    skip = frozenset(exclude)
    merged: list[dict[str, Any]] = []
    for page in bucket_pages(store, metric, definition, manifest, window):
        merged = merge_parts(
            [
                *merged,
                *(
                    {**part, "group_key": label(part)}
                    for part in page
                    if part["bucket_start"] not in skip
                ),
            ],
            ("group_key", "scope_key", "stratum_key"),
            sketches=definition.kind in SKETCH_KINDS,
        )
    return merged


def _aggregate(store, metric, definition, manifest, window, *, exclude=()):
    parts = window_parts(store, metric, definition, manifest, window, exclude=exclude)
    return combine_definition(definition, parts)[0]


def _aggregate_periods(
    store, metric, definition, manifest, current, previous, *, exclude=()
):
    """(current, previous) as two independent overall reads of one scan.

    Each period has its own scope guard and stratum merge, exactly as if it had
    been read alone; an empty one has the ordinary no-data result.
    """
    start = current["window_start"]
    parts = window_parts(
        store,
        metric,
        definition,
        manifest,
        {**current, "window_start": previous["window_start"]},
        exclude=exclude,
        label=lambda part: part["bucket_start"] >= start,
    )
    return tuple(
        combine_definition(
            definition, [part for part in parts if part["group_key"] is period]
        )[0]
        for period in (True, False)
    )


def point(row, definition):
    shaped = shape_result(row, include_uncertainty=True)
    recipe = field_recipe(definition)
    return {
        "value": shaped["value"],
        "point_status": shaped["status"],
        "rate_eligible": bool(recipe.formula and recipe.formula.rate_eligible),
        "weighted": definition.weighting == "inverse_probability",
        "unit": definition.unit,
        "value_format": definition.value_format,
        "unit_noun": NOUNS[definition.level],
        "value_mode": "materialized",
        "eligible_count": shaped["unit_count"],
        "evaluated_count": shaped["valid_count"],
        "missing_count": shaped["missing_count"],
        "uncertainty": shaped["uncertainty"],
    }


def window_is_calculated(definition, window):
    """A completed bounded backfill does not prove earlier windows were empty."""
    from tracer.services.derived_metrics.backfill import forward_coverage_start

    coverage = forward_coverage_start(definition)
    if coverage is not None:
        # Start with no history: only units starting at or after coverage_start
        # are computed, so its containing bucket holds only part of its units.
        # effective_window floors window_start to a bucket start; the earliest
        # fully computed window therefore starts at the first 15-minute boundary
        # at or after coverage_start. At an exact boundary that bucket is whole.
        boundary = coverage.replace(
            minute=coverage.minute // 15 * 15, second=0, microsecond=0
        )
        if boundary < coverage:
            boundary += QUARTER
        return window["window_start"] >= boundary
    cursor = getattr(definition, "backfill_cursor", None) or {}
    if not cursor.get("start"):
        return True  # legacy versions have no bounded-backfill cursor
    start = datetime.fromisoformat(cursor["start"])
    if start.tzinfo is None:
        raise MetricUnavailableError(message="Metric backfill coverage is unavailable.")
    return window["window_start"] >= start


def _not_calculated_yet(stop, reason, message):
    return MetricUnavailableError(
        "window_not_calculated_yet",
        f"Values are final through {stop.astimezone(UTC):%Y-%m-%d %H:%M} UTC. "
        + message,
        calculated_through=stop,
        reason=reason,
    )


def require_calculated_window(
    definition,
    window,
    manifest=None,
    *,
    whole=False,
    store=None,
    metric=None,
    include_start=None,
):
    """Reject a window with no final bucket; return its Finality (or None).

    A window holding no final bucket would claim "no data" (or a partial
    count) while its units are not calculated or still open, so it is
    window_not_calculated_yet with the reason and where final values stop. A
    window holding some is answered over its final buckets only, disclosing
    the rest. ``whole`` (a durable snapshot) needs every bucket final: it never
    freezes a partial window.
    """
    if metric is not None:
        from tracer.services.derived_metrics.source_retention import require_window

        require_window(
            metric.organization_id, window["window_start"], manifest=manifest
        )
    if not window_is_calculated(definition, window):
        raise MetricUnavailableError(
            "window_not_calculated",
            "This window predates the completed metric backfill. Choose a later start.",
        )
    if "window_end" not in window:
        return None
    finality = read_finality(
        store, metric, definition, manifest, window, include_start=include_start
    )
    if finality is None:
        return None
    nonfinal = finality.nonfinal(window)
    if len(nonfinal) == math.ceil(
        (window["window_end"] - window["window_start"]) / QUARTER
    ):
        # Final values stop at the settled bound or earlier.
        raise _not_calculated_yet(
            min(finality.complete_through(window), finality.settled),
            finality.reason(window),
            "This window is not final yet.",
        )
    if whole and nonfinal:
        stop = finality.complete_through(window)
        raise _not_calculated_yet(
            stop,
            finality.uncalculated if stop >= finality.calculated else "settling",
            "A snapshot needs its whole window final: choose an earlier end or "
            "retry after the next calculation.",
        )
    return finality


def _disclosure(finality, window):
    """complete_through, partial and the non-final counts of a window read."""
    if finality is None:
        return {"complete_through": None, "partial": False}
    return finality.disclosure(window)


def read_kpi(metric, data, *, store=None):
    window = effective_window(data["window_start"], data["window_end"])
    duration = window["window_end"] - window["window_start"]
    previous = {
        **window,
        "window_start": window["window_start"] - duration,
        "window_end": window["window_start"],
    }
    with metric_read(metric, store=store) as (store, manifest, definition):
        from tracer.services.derived_metrics.source_retention import window_retained

        previous_available = window_is_calculated(
            definition, previous
        ) and window_retained(
            metric.organization_id, previous["window_start"], manifest=manifest
        )
        # One complete-key proof covers both periods. The reported current
        # window is unchanged; previous/open buckets never enter its totals.
        finality = require_calculated_window(
            definition,
            window,
            manifest,
            store=store,
            metric=metric,
            include_start=previous["window_start"] if previous_available else None,
        )
        # The value is over the window's FINAL buckets only: never one past
        # the calculated or settle bound, nor one holding an open unit (a
        # long-open session must not freeze the rest of the window).
        exclude = finality.nonfinal(window) if finality else ()
        # The previous period is compared only if it is wholly final.
        previous_final = previous_available and (
            finality is None
            or (
                previous["window_end"] <= finality.settled
                and not any(
                    previous["window_start"] <= bucket < previous["window_end"]
                    for bucket in finality.opened
                )
            )
        )
        if previous_final:
            current_row, previous_row = _aggregate_periods(
                store,
                metric,
                definition,
                manifest,
                window,
                previous,
                exclude=exclude,
            )
            prior = point(previous_row, definition)
        else:
            current_row = _aggregate(
                store, metric, definition, manifest, window, exclude=exclude
            )
            prior = None
        current = point(current_row, definition)
        delta = (
            current["value"] - prior["value"]
            if prior is not None
            and current["value"] is not None
            and prior["value"] is not None
            else None
        )
        if delta is not None and not math.isfinite(delta):
            delta = None
        from tracer.services.derived_metrics.source_retention import require_window

        require_window(
            metric.organization_id, window["window_start"], manifest=manifest
        )
        if previous_final:
            require_window(
                metric.organization_id, previous["window_start"], manifest=manifest
            )
        return {
            "provenance": provenance(
                manifest, definition, finality.calculated if finality else None
            ),
            "effective_window": window,
            **_disclosure(finality, window),
            "current": current,
            "previous": prior,
            "delta": delta,
            "delta_uncertainty": {
                "status": "not_estimable",
                "reason": "no_value"
                if delta is None
                else "paired_covariance_unavailable",
                "method": "",
                "std_error": None,
                "ci_low": None,
                "ci_high": None,
            },
        }


def read_trend(metric, data, *, store=None):
    window = effective_window(data["window_start"], data["window_end"])
    count = data.get("points", 30)
    if not 1 <= count <= 90:
        raise MetricInputError({"points": "Use 1 to 90 points."})
    buckets = int((window["window_end"] - window["window_start"]) / QUARTER)
    width = math.ceil(buckets / count)
    with metric_read(metric, store=store) as (store, manifest, definition):
        finality = require_calculated_window(
            definition, window, manifest, store=store, metric=metric
        )
        group_by = data.get("group_by", "")
        dimensions = list(definition.group_dims or [])
        allowed_groups = dimensions or (
            [definition.cohort_key] if definition.cohort_key else []
        )
        if group_by and group_by not in allowed_groups:
            raise MetricInputError(
                {"group_by": "Choose a dimension stored by this definition."}
            )
        position = dimensions.index(group_by) if group_by in dimensions else None

        def label(part):
            """(trend point, displayed group) of a stored bucket part."""
            index = (part["bucket_start"] - window["window_start"]) // (width * QUARTER)
            key = part["group_key"] if group_by else ""
            # Dimensions are an array of tagged JSON strings. Preserve structural
            # missing/mixed/Other markers instead of turning them into empty values.
            if position is not None and key not in (OTHER_GROUP, MIXED):
                key = json.loads(key)[position]
            return index, key

        # The whole window reaches the combiner before its scope guard: a point
        # or group boundary cannot hide mixed sampling scopes.
        rows = combine_definition(
            definition,
            window_parts(store, metric, definition, manifest, window, label=label),
            rollup="cohort",
        )
        result = []
        seen = set()
        for row in rows:
            index, key = row["group_key"]
            seen.add(index)
            start = window["window_start"] + index * width * QUARTER
            result.append(
                {
                    **point(row, definition),
                    "group_key": key,
                    "window_start": start,
                    "window_end": min(start + width * QUARTER, window["window_end"]),
                }
            )
        if not group_by:
            for index in range(math.ceil(buckets / width)):
                if index in seen:
                    continue
                start = window["window_start"] + index * width * QUARTER
                result.append(
                    {
                        **point(empty_row(), definition),
                        "group_key": "",
                        "window_start": start,
                        "window_end": min(
                            start + width * QUARTER, window["window_end"]
                        ),
                    }
                )
        if finality is not None:
            # A point is final only if every bucket in it is; otherwise it is
            # not_calculated (past the calculated bound) or settling, never a
            # partial value and never "no data". An open unit holds only its
            # own bucket.
            def status(row):
                if row["window_start"] >= finality.calculated:
                    return "not_calculated"
                span = {
                    "window_start": row["window_start"],
                    "window_end": row["window_end"],
                }
                return "settling" if finality.nonfinal(span) else None

            result = [
                row
                if status(row) is None
                else {
                    **row,
                    **point(empty_row(), definition),
                    "point_status": status(row),
                }
                for row in result
            ]
        result.sort(key=lambda row: (row["window_start"], row["group_key"]))
        from tracer.services.derived_metrics.source_retention import require_window

        require_window(
            metric.organization_id, window["window_start"], manifest=manifest
        )
        return {
            "provenance": provenance(
                manifest, definition, finality.calculated if finality else None
            ),
            **_disclosure(finality, window),
            "effective_window": window,
            "results": result,
        }


def empty_row():
    return {
        "group_key": "",
        "value": None,
        "numerator": None,
        "denominator": None,
        "status": "no_data",
        "unit_count": 0,
        "valid_count": 0,
        "missing_count": 0,
        "invalid_probability_count": 0,
    }


def _retention_policy(metric):
    provider = getattr(settings, "METRICS_RETENTION_DAYS_PROVIDER", "")
    if not provider:
        raise MetricUnavailableError(
            message="Current evidence retention policy is unavailable."
        )
    policy = import_string(provider)
    return lambda: policy(metric.organization_id)


_EVIDENCE_WINDOW = (
    "row_deleted = 0 AND workspace_id = %(evidence_workspace)s "
    "AND unit_start >= %(evidence_start)s AND unit_start < %(evidence_end)s"
)


def _evidence_scope(metric, definition, window):
    """Arguments shared by the reads of a definition's own units in a window."""
    return {
        "org_id": metric.organization_id,
        "project_id": metric.project_id,
        "key_in": {
            "field_id": (metric.id,),
            "field_version": (definition.version,),
            "level": (definition.level,),
        },
        "params": {
            "evidence_workspace": str(metric.workspace_id),
            "evidence_start": window["window_start"],
            "evidence_end": window["window_end"],
        },
    }


def _unit_rows(store, metric, definition, manifest, window, ids, cutoff):
    """Committed rows of explicit units; an expired one keeps only its id."""
    scope = _evidence_scope(metric, definition, window)
    scope["key_in"]["unit_id"] = tuple(ids)
    rows = read_committed(
        store, FIELD_VALUES, manifest, where=_EVIDENCE_WINDOW, **scope
    )
    return [
        expired_cell(row) if cutoff is not None and row["unit_start"] < cutoff else row
        for row in rows
    ]


def _with_influence(row, formula, total):
    """The change of the total if this unit were left out, and its rank.

    Uses the estimator's complete cases, not the displayed per-unit value: a
    complete ratio with d=0 has no per-unit value but still contributes to the
    pooled numerator. A unit the total did not count ranks last.
    """
    n, d, complete = formula.parts(row["inputs"])
    p = row["sample_probability"]
    influence = None
    if (
        complete
        and not row["invalid_probability"]
        and usable_probability(p)
        and total["value"] is not None
    ):
        if formula.kind in {"sum", "count_if"}:
            influence = n / p
        elif rest := total["denominator"] - d / p:
            influence = total["value"] - (total["numerator"] - n / p) / rest
        if influence is not None and not math.isfinite(influence):
            influence = None
    return {
        **row,
        "influence": influence,
        "rank_score": -1.0 if influence is None else abs(influence),
    }


def _failing(row, definition):
    # No-value/open rows are not Boolean failures. Count failures have a truthful
    # zero effect, so filtering only by negative influence would lose them all.
    if row["status"] != "ok":
        return False
    if definition.kind in {"share", "count"}:
        return row["value_bool"] == 0
    # Among valued units, select those pulling the value down, not merely the
    # largest absolute contributors (which can instead be pulling it up).
    return row["influence"] is not None and row["influence"] < 0


def _driver_rows(
    store, metric, definition, manifest, window, total, *, exclude, after, count
):
    """The ``count`` failing units with the largest effect, after a cursor."""
    formula = field_recipe(definition).formula
    skip = frozenset(exclude)
    best: list[dict[str, Any]] = []
    units = 0

    def order(row):
        return -row["rank_score"], row["unit_id"]

    for page in committed_pages(
        store,
        FIELD_VALUES,
        manifest,
        where=_EVIDENCE_WINDOW,
        **_evidence_scope(metric, definition, window),
    ):
        settled = [
            row
            for row in page
            if row["status"] != "open" and row["bucket_start"] not in skip
        ]
        units += len(settled)
        ranked = (_with_influence(row, formula, total) for row in settled)
        best = heapq.nsmallest(
            count,
            [
                *best,
                *(
                    row
                    for row in ranked
                    if _failing(row, definition)
                    and (after is None or order(row) > after)
                ),
            ],
            key=order,
        )
    if units != total["unit_count"]:
        # Totals and evidence are published together. A difference must not
        # masquerade as a complete driver list.
        raise MetricUnavailableError(
            "span_evidence_unavailable",
            "Committed evidence is incomplete; refresh this window before reading drivers.",
        )
    return best


def _driver_cursor(after, context):
    """The ``(-score, unit)`` position of a signed cursor, or None."""
    if not after:
        return None
    try:
        cursor = signing.loads(after, salt=CURSOR_SALT)
        if cursor["context"] != context or not math.isfinite(cursor["score"]):
            raise ValueError
        return -cursor["score"], str(cursor["unit"])
    except (signing.BadSignature, KeyError, TypeError, ValueError) as exc:
        raise MetricInputError(
            {"after": "Cursor changed or expired. Start from the first page."}
        ) from exc


def _unit_value(row, unit_id=None):
    if row is None:
        return {
            "unit_id": unit_id,
            "status": "not_calculated",
            "no_value_reason": "not_calculated",
            "value_number": None,
            "value_bool": None,
            "value_text": None,
            "inputs": {},
            "inputs_bool": {},
            "inputs_text": {},
            "eligible_count": 0,
            "evaluated_count": 0,
            "missing_count": 0,
            "influence": None,
        }
    state = (
        "value"
        if row["status"] == "ok"
        else ("in_progress" if row["status"] == "open" else "no_value")
    )
    numeric_inputs = {
        key: value if value is None or math.isfinite(value) else None
        for key, value in row["inputs"].items()
    }
    return {
        "unit_id": row["unit_id"],
        "status": state,
        "no_value_reason": row["no_value_reason"] if state == "no_value" else "",
        **{
            key: row[key] if state == "value" else None
            for key in ("value_number", "value_text")
        },
        "value_bool": bool(row["value_bool"])
        if state == "value" and row["value_bool"] is not None
        else None,
        "inputs": numeric_inputs if state != "in_progress" else {},
        "inputs_bool": {
            key: None if value is None else bool(value)
            for key, value in row["inputs_bool"].items()
        }
        if state != "in_progress"
        else {},
        "inputs_text": row["inputs_text"] if state != "in_progress" else {},
        "eligible_count": int(
            state != "in_progress" and row["no_value_reason"] != "retention_expired"
        ),
        "evaluated_count": int(
            state == "value" or row["no_value_reason"] == "zero_denominator"
        ),
        "missing_count": int(
            row["no_value_reason"]
            in {"missing_inputs", "attribute_absent", "not_evaluated"}
        ),
        "influence": row.get("influence"),
    }


def _cursor_context(metric, definition, manifest, window):
    return sha256(
        ":".join(
            map(
                str,
                (
                    metric.id,
                    definition.id,
                    manifest.id,
                    window["window_start"],
                    window["window_end"],
                ),
            )
        ).encode()
    ).hexdigest()


def read_units(metric, data, *, drivers=False, store=None, retention_days=None):
    window = effective_window(data["window_start"], data["window_end"])
    ids = None if drivers else tuple(dict.fromkeys(data["unit_ids"]))
    if ids is not None and not 1 <= len(ids) <= 100:
        raise MetricInputError({"unit_ids": "Use 1 to 100 unit ids."})
    limit = data.get("limit", 20) if ids is None else len(ids)
    if not 1 <= limit <= 100:
        raise MetricInputError({"limit": "Use 1 to 100 rows."})
    with metric_read(metric, store=store) as (store, manifest, definition):
        if drivers and definition.kind in {"unique_count", "percentile"}:
            raise MetricUnavailableError(
                "metric_drivers_unavailable",
                "Exact leave-one-out drivers cannot be recovered from distinct or percentile sketches.",
            )
        through = calculated_through(manifest, definition)
        requested, finality = window, None
        exclude: Sequence[Any] = ()
        if drivers:
            # Drivers rank units of the window's final buckets only.
            finality = require_calculated_window(
                definition, window, manifest, store=store, metric=metric
            )
            exclude = finality.nonfinal(window) if finality else ()
        if (
            not drivers
            and data["context"] == "users"
            and definition.level == "conversation"
        ):
            raise MetricUnavailableError(
                "user_projection_unavailable",
                "Conversation values on Users require the shared per-user projection reader.",
            )
        if not drivers and data["context"] != CONTEXTS[definition.level]:
            raise MetricInputError(
                {"context": "Use the metric's native grain for unit values."}
            )
        policy = retention_days or _retention_policy(metric)
        cutoff = retention_cutoff(policy())
        if drivers and cutoff is not None and window["window_start"] < cutoff:
            raise MetricUnavailableError(
                "retention_expired",
                "This window includes expired source data. Choose a later start.",
            )
        context = _cursor_context(metric, definition, manifest, window)
        if ids is None:
            rows = _driver_rows(
                store,
                metric,
                definition,
                manifest,
                window,
                _aggregate(
                    store, metric, definition, manifest, window, exclude=exclude
                ),
                exclude=exclude,
                after=_driver_cursor(data.get("after", ""), context),
                count=limit + 1,
            )
        else:
            rows = _unit_rows(store, metric, definition, manifest, window, ids, cutoff)
        final_cutoff = retention_cutoff(policy())
        if final_cutoff and any(
            row["unit_start"] < final_cutoff
            and row["no_value_reason"] != "retention_expired"
            for row in rows
        ):
            raise MetricUnavailableError(
                "retention_expired",
                "Evidence retention changed during the read. Retry.",
            )
        next_cursor = None
        if drivers:
            if len(rows) > limit:
                last = rows[limit - 1]
                next_cursor = signing.dumps(
                    {
                        "context": context,
                        "score": last["rank_score"],
                        "unit": last["unit_id"],
                    },
                    salt=CURSOR_SALT,
                )
            results = [_unit_value(row) for row in rows[:limit]]
        else:
            assert ids is not None  # ids is None only for drivers
            by_id = {row["unit_id"]: row for row in rows}
            results = [_unit_value(by_id.get(unit), unit) for unit in ids]
        return {
            "provenance": provenance(manifest, definition, through),
            "effective_window": requested,
            **(_disclosure(finality, requested) if drivers else {}),
            "results": results,
            "next_cursor": next_cursor,
        }


def read_history(metric, data):
    """Bounded keyset merge; attempts must explicitly include this metric version."""
    _check_metric(metric)
    from tracer.models.derived_metric import DerivedMetricRun
    from tracer.serializers.derived_metric import DerivedMetricRunSerializer

    snapshots = DerivedMetricRun.objects.filter(
        definition__metric=metric, kind="snapshot"
    ).select_related("definition")
    versions = DerivedMetricVersion.objects.filter(metric=metric)
    attempts = MetricRefreshAttempt.objects.filter(
        project_id=metric.project_id,
        metric_versions__contains=[{"metric_id": str(metric.id)}],
    )
    before = data.get("before")
    if before:
        anchor = (
            versions.filter(pk=before).first()
            or attempts.filter(pk=before).first()
            or snapshots.filter(pk=before).first()
        )
        if anchor is None:
            raise MetricInputError({"before": "Unknown history cursor in this metric."})
        condition = Q(created_at__lt=anchor.created_at) | Q(
            created_at=anchor.created_at, id__lt=anchor.id
        )
        versions, attempts = versions.filter(condition), attempts.filter(condition)
        snapshots = snapshots.filter(condition)
    limit = data.get("limit", 30)
    if not 1 <= limit <= 100:
        raise MetricInputError({"limit": "Use 1 to 100 history entries."})
    # One keyset over versions, attempts and snapshots; obj's model follows kind.
    rows: list[tuple[datetime, UUID, str, Any]] = [
        (v.created_at, v.id, "version", v)
        for v in versions.order_by("-created_at", "-id")[: limit + 1]
    ]
    rows += [
        (a.created_at, a.id, "recalculation", a)
        for a in attempts.order_by("-created_at", "-id")[: limit + 1]
    ]
    rows += [
        (s.created_at, s.id, "snapshot", s)
        for s in snapshots.order_by("-created_at", "-id")[: limit + 1]
    ]
    rows.sort(key=lambda row: (row[0], row[1]), reverse=True)
    from tracer.serializers.derived_metric import DerivedMetricVersionSerializer

    return {
        "results": [
            {
                "kind": kind,
                "created_at": created,
                "definition": DerivedMetricVersionSerializer(obj).data
                if kind == "version"
                else None,
                "snapshot": DerivedMetricRunSerializer(obj).data
                if kind == "snapshot"
                else None,
                "status": obj.backfill_status
                if kind == "version"
                else obj.status
                if kind == "snapshot"
                else obj.state,
            }
            for created, _id, kind, obj in rows[:limit]
        ],
        "next_cursor": str(rows[limit - 1][1]) if len(rows) > limit else None,
    }
