"""Bounded source previews for Observe-to-dataset imports."""

from collections import Counter
from datetime import UTC, timedelta
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

from tracer.models.observation_span import EvalLogger
from tracer.serializers.filters import BoundedFilterListField
from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder
from tracer.services.clickhouse.read_budget import ReadDeadline, is_read_budget_error
from tracer.services.clickhouse.v2 import get_reader, reader_with_server_cap
from tracer.services.clickhouse.v2.span_reader import _FINAL_SKIP_INDEX_SETTINGS
from tracer.services.eval_quality import pg_scored_q
from tracer.services.eval_tiles import _verdict_value
from tracer.services.filter_principal_context import (
    bind_request_my_annotations_principal,
)

if TYPE_CHECKING:
    from datetime import datetime

MAX_SOURCES = 200
# Completed eval results read, newest first, to find a capped preview's
# failures; past this many the failure count is left unknown.
MAX_FAILURE_SCAN = 5000
# Up to MAX_FAILURE_SCAN trace ids and as many session ids reach the failure
# reads' query text, about 40 bytes each: past ClickHouse's default 256 KiB
# max_query_size, so those two reads raise it.
_FAILURE_READ_SETTINGS = {"max_query_size": 2_097_152}
# How far back a preview without pinned ids or Observe filters reads.
SOURCE_WINDOWS = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "14d": timedelta(days=14),
    "30d": timedelta(days=30),
}
DEFAULT_SOURCE_WINDOW = "7d"
_SOURCE_ID_COLUMNS = {
    "trace_ids": "trace_id",
    "span_ids": "id",
    "session_ids": "trace_session_id",
}


class DatasetSourcePreviewSerializer(serializers.Serializer):
    # Picked ids belong to a project, so it is read from them when left out.
    project = serializers.UUIDField(required=False)
    source_kind = serializers.ChoiceField(choices=["traces", "spans", "sessions"])
    failures_only = serializers.BooleanField(default=True)
    filters = BoundedFilterListField(required=False)
    exclude_ids = serializers.ListField(
        child=serializers.CharField(max_length=128), required=False, max_length=200
    )
    trace_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, max_length=200
    )
    span_ids = serializers.ListField(
        child=serializers.CharField(max_length=128), required=False, max_length=200
    )
    session_ids = serializers.ListField(
        child=serializers.CharField(max_length=255), required=False, max_length=200
    )
    # How far back to look when nothing else bounds the read (7 days without
    # one). Pinned ids and an Observe selection carry their own bounds.
    window = serializers.ChoiceField(choices=list(SOURCE_WINDOWS), required=False)

    def validate_filters(self, filters):
        if not any(BaseQueryBuilder.is_datetime_filter(item) for item in filters):
            raise serializers.ValidationError(
                "An Observe selection must include its date window."
            )
        return filters

    def validate(self, attrs):
        if "project" not in attrs and not any(
            attrs.get(key) for key in _SOURCE_ID_COLUMNS
        ):
            raise serializers.ValidationError({"project": "This field is required."})
        if "filters" in attrs and attrs["source_kind"] == "sessions":
            raise serializers.ValidationError(
                {"filters": "Observe filter selections must use traces or spans."}
            )
        if "window" in attrs and any(
            key in attrs for key in ("filters", *_SOURCE_ID_COLUMNS)
        ):
            raise serializers.ValidationError(
                {"window": "A window applies only when nothing is selected."}
            )
        if "exclude_ids" in attrs and "filters" not in attrs:
            raise serializers.ValidationError(
                {"exclude_ids": "Exclusions require an Observe filter selection."}
            )
        return attrs


class DatasetSourceItemSerializer(serializers.Serializer):
    span_id = serializers.CharField()
    trace_id = serializers.CharField()
    session_id = serializers.CharField(allow_null=True)
    name = serializers.CharField()
    start_time = serializers.DateTimeField()


class DatasetSourceResultSerializer(serializers.Serializer):
    # The project the items were read from, also when the request named none.
    project_id = serializers.UUIDField()
    items = DatasetSourceItemSerializer(many=True)
    limited = serializers.BooleanField()
    limit = serializers.IntegerField()
    matching = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        help_text=(
            "Every matching trace, session or span, past the preview cap. Null "
            "when it cannot be counted: a capped failures-only preview or a "
            "capped Observe selection."
        ),
    )


class DatasetSourceResponseSerializer(serializers.Serializer):
    result = DatasetSourceResultSerializer()


class DatasetImportResultSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    dataset_name = serializers.CharField(required=False)
    status = serializers.CharField()
    message = serializers.CharField(required=False)
    rows_created = serializers.IntegerField(required=False, min_value=0)
    added = serializers.IntegerField(required=False, min_value=0)
    skipped = serializers.IntegerField(required=False, min_value=0)
    schema_enforced = serializers.BooleanField(required=False)


class DatasetImportResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetImportResultSerializer()


def _eval_results(project, since):
    """Completed eval results of ``project`` (since ``since`` when given);
    evaluation provenance is bound too, since caller-supplied telemetry ids
    can collide across projects."""
    results = EvalLogger.no_workspace_objects.filter(
        Q(custom_eval_config__project=project)
        | Q(custom_eval_config__isnull=True, trace__project=project)
        | Q(custom_eval_config__isnull=True, trace_session__project=project),
        status="completed",
        error=False,
        deleted=False,
    )
    # A late span's eval is not assessed: it never reads as a fail verdict.
    results = results.filter(pg_scored_q("observation_span__"))
    if since is not None:
        results = results.filter(created_at__gte=since)
    return results


def _failing_sources(project, since):
    """The failing trace and session ids since ``since``, or None when there
    are more than MAX_FAILURE_SCAN results to read."""
    results = list(
        _eval_results(project, since)
        .order_by("-created_at", "-id")
        .values(
            "trace_id",
            "trace_session_id",
            "output_bool",
            "output_str",
            "output_float",
        )[: MAX_FAILURE_SCAN + 1]
    )
    if len(results) > MAX_FAILURE_SCAN:
        return None
    traces, sessions = set(), set()
    for result in results:
        if _verdict_value(result) != "fail":
            continue
        if result["trace_id"]:
            traces.add(str(result["trace_id"]))
        if result["trace_session_id"]:
            sessions.add(str(result["trace_session_id"]))
    return traces, sessions


def preview_sources(project, options, *, request=None):
    """Preview a scoped Observe selection, or the newest ``window`` (a week
    without one) for standalone use."""
    kind = options["source_kind"]
    since = None
    selection_limited = False
    scoped = "filters" in options
    if scoped:
        from model_hub.services.bulk_selection import (
            resolve_filtered_span_ids,
            resolve_filtered_trace_ids,
        )

        # These are the same bounded resolvers used by all-matching queue
        # actions: predicates and exclusions apply BEFORE the preview cap.
        resolver = (
            resolve_filtered_span_ids if kind == "spans" else resolve_filtered_trace_ids
        )
        try:
            # Match the grid's authenticated annotation cohort without mutating
            # the validated payload or trusting a previously bound principal.
            filters = bind_request_my_annotations_principal(request, options["filters"])
            selection = resolver(
                project_id=project.id,
                organization=project.organization,
                filters=filters,
                exclude_ids=options.get("exclude_ids", []),
                cap=MAX_SOURCES,
                user=getattr(request, "user", None),
            )
        except ValueError as exc:
            # User-relative filters without request context must not broaden
            # into a project-wide preview. The sheet displays this refusal.
            raise serializers.ValidationError({"filters": str(exc)}) from exc
        selection_limited = selection.truncated
        if not selection.ids:
            return {"items": [], "limited": selection_limited, "limit": MAX_SOURCES}
        key = "span_ids" if kind == "spans" else "trace_ids"
        options = {**options, key: selection.ids}
        since, now = cast(
            "tuple[datetime, datetime]",
            BaseQueryBuilder.parse_time_range(options["filters"], strict=True),
        )
        since, now = since.replace(tzinfo=UTC), now.replace(tzinfo=UTC)
    elif not any(key in options for key in _SOURCE_ID_COLUMNS):
        # Only discovery gets an implicit window. Pinned rows are bounded by
        # their IDs and may come from an older Observe window.
        now = timezone.now()
        since = now - SOURCE_WINDOWS[options.get("window") or DEFAULT_SOURCE_WINDOW]
    # Pinned IDs may span full retention, so prune by the ID bloom indexes,
    # which ClickHouse disables under FINAL by default. That setting must not
    # meet an ``is_deleted`` predicate (its minmax index could prune a row's
    # newest version); the ReplacingMergeTree(_version, is_deleted) engine
    # already drops deleted rows under FINAL.
    pinned = any(key in options for key in _SOURCE_ID_COLUMNS)
    where = ["project_id = %(project)s", "org_id = %(org)s"]
    if not pinned:
        where.append("is_deleted = 0")
    params: dict[str, str | datetime | tuple[str, ...]] = {
        "project": str(project.id),
        "org": str(project.organization_id),
    }
    if since is not None:
        where.append("start_time >= %(since)s")
        where.append("start_time < %(now)s" if scoped else "start_time <= %(now)s")
        params.update(since=since, now=now)
    if kind != "spans":
        where.append("parent_span_id = ''")
    if kind == "sessions":
        where.append("trace_session_id IS NOT NULL")
    column: str | int | None
    for key, column in _SOURCE_ID_COLUMNS.items():
        if key in options:
            if not options[key]:
                return {"items": [], "limited": False, "limit": MAX_SOURCES}
            where.append(f"{column} IN %({key})s")
            params[key] = tuple(str(value) for value in options[key])
    # All reads share one wall, which ClickHouse enforces: a page the person left
    # does not keep it busy.
    deadline = ReadDeadline.start(
        getattr(settings, "INTERACTIVE_READ_DEFAULT_WALL_MS", 30_000)
    )

    def read(sql, values, query_settings=None):
        with reader_with_server_cap(deadline.remaining_ms(), get_reader) as reader:
            return reader._client.query(
                sql,
                parameters=values,
                **({"settings": query_settings} if query_settings else {}),
            ).result_rows

    # Read identifiers and labels only. The worker reads payloads after confirmation.
    try:
        rows = read(
            "SELECT id, trace_id, trace_session_id, name, start_time FROM spans FINAL WHERE "
            + " AND ".join(where)
            + " ORDER BY start_time DESC, id LIMIT 201",
            params,
            _FINAL_SKIP_INDEX_SETTINGS if pinned else None,
        )
        matching = None
        failing = None
        if (
            len(rows) > MAX_SOURCES
            and not selection_limited
            and not pinned
            and options["failures_only"]
            and kind != "spans"
        ):
            # The newest 200 rows may hold none of the failures. Read the
            # window's failing ids first, then list and count only rows that
            # carry one, on the same predicates.
            failing = _failing_sources(project, since)
        if failing is not None:
            failed_traces, failed_sessions = failing
            clauses, failure_params = [], {}
            if failed_traces:
                failure_params["failed_traces"] = tuple(sorted(failed_traces))
                if kind == "sessions":
                    # A session that holds a failing trace is a failing session:
                    # list all of its root traces, as the per-row filter below
                    # does, not only the failing trace's own root.
                    clauses.append(
                        "trace_session_id IN (SELECT trace_session_id FROM spans "
                        "FINAL WHERE project_id = %(project)s AND org_id = %(org)s "
                        "AND is_deleted = 0 AND trace_session_id IS NOT NULL "
                        "AND trace_id IN %(failed_traces)s)"
                    )
                else:
                    clauses.append("trace_id IN %(failed_traces)s")
            # A session-level failure marks every trace of its session, as the
            # per-row filter below does, for traces previews too.
            if failed_sessions:
                clauses.append("trace_session_id IN %(failed_sessions)s")
                failure_params["failed_sessions"] = tuple(sorted(failed_sessions))
            if not clauses:
                rows = []
            else:
                where = [*where, "(" + " OR ".join(clauses) + ")"]
                params = {**params, **failure_params}
                rows = read(
                    "SELECT id, trace_id, trace_session_id, name, start_time "
                    "FROM spans FINAL WHERE "
                    + " AND ".join(where)
                    + " ORDER BY start_time DESC, id LIMIT 201",
                    params,
                    _FAILURE_READ_SETTINGS,
                )
        if (
            len(rows) > MAX_SOURCES
            and not selection_limited
            and (not options["failures_only"] or failing is not None)
        ):
            # The full count on the same predicates. A failures-only count
            # exists only when the failing ids were read first, above.
            unit = {
                "traces": "uniqExact(trace_id)",
                "sessions": "uniqExact(trace_session_id)",
                "spans": "count()",
            }[kind]
            try:
                counted = read(
                    f"SELECT {unit} FROM spans FINAL WHERE " + " AND ".join(where),
                    params,
                    _FAILURE_READ_SETTINGS if failing is not None else None,
                )
                matching = int(counted[0][0]) if counted else 0
            except Exception as exc:
                # The list is there: it is shown without its count.
                if not is_read_budget_error(exc):
                    raise
    except Exception as exc:
        if not is_read_budget_error(exc):
            raise
        raise serializers.ValidationError(
            "This data took too long to read. Open the project in Observe, choose "
            "a shorter date range and add the traces from there."
        ) from exc
    if scoped and kind == "spans":
        # The resolver returns bare span IDs. Another span in this window can
        # carry the same ID (for example under a different trace) without
        # matching the filters. The sheet and the import select by span ID
        # alone, so refuse rather than offer a span outside the selection.
        counts = Counter(str(row[0]) for row in rows)
        shared = sorted(span_id for span_id, count in counts.items() if count > 1)
        if shared:
            raise serializers.ValidationError(
                f"Span {shared[0]} shares its ID with another span, so this "
                "selection can't be imported safely. Uncheck that span in "
                "Observe or narrow the filters, then try again."
            )
    limited = selection_limited or len(rows) > MAX_SOURCES
    rows = rows[:MAX_SOURCES]
    if options["failures_only"] and rows:
        traces = [str(row[1]) for row in rows]
        sessions = [str(row[2]) for row in rows if row[2]]
        # Bind evaluation provenance as well as source IDs: caller-supplied
        # telemetry identifiers can collide across projects.
        failed = _eval_results(project, since).filter(
            Q(trace_id__in=traces) | Q(trace_session_id__in=sessions),
        )
        failed = failed.values(
            "trace_id",
            "observation_span_id",
            "trace_session_id",
            "target_type",
            "output_bool",
            "output_str",
            "output_float",
        )
        failed_traces, failed_spans, failed_sessions = set(), set(), set()
        for result in failed.iterator(chunk_size=500):
            if _verdict_value(result) != "fail":
                continue
            if kind != "spans" or result["target_type"] == "trace":
                failed_traces.add(str(result["trace_id"]))
            failed_spans.add(str(result["observation_span_id"]))
            failed_sessions.add(str(result["trace_session_id"]))
        if kind == "sessions":
            failed_sessions.update(
                str(row[2]) for row in rows if row[2] and str(row[1]) in failed_traces
            )
        rows = [
            row
            for row in rows
            if str(row[0]) in failed_spans
            or str(row[1]) in failed_traces
            or (row[2] and str(row[2]) in failed_sessions)
        ]
    if not limited:
        column = {"traces": 1, "sessions": 2}.get(kind)
        matching = (
            len(rows)
            if column is None
            else len({str(row[column]) for row in rows if row[column]})
        )
    return {
        "items": [
            {
                "span_id": str(row[0]),
                "trace_id": str(row[1]),
                "session_id": str(row[2]) if row[2] else None,
                "name": row[3],
                "start_time": row[4].isoformat(),
            }
            for row in rows
        ],
        "limited": limited,
        "limit": MAX_SOURCES,
        "matching": matching,
    }


def validate_import_mapping(mapping, *, new_columns=True, session_fields=False):
    """Validate the complete mapping before creating destination state."""
    from model_hub.models.choices import DataTypeChoices
    from tracer.services.clickhouse.v2.span_reader import _EXPORT_FIELD_COLUMNS

    supported_fields = (
        {"turns", "session_id", "user_id", "metrics"}
        if session_fields
        else set(_EXPORT_FIELD_COLUMNS)
        | {
            "child_spans",
            "eval_metrics",
            "annotation_metrics",
        }
    )
    names = []
    for item in mapping:
        name = item.get("col_name")
        if not isinstance(name, str) or not name.strip() or len(name) > 255:
            raise ValueError(
                "A nonempty column name of at most 255 characters is required"
            )
        if new_columns and item.get("data_type") not in {
            choice.value for choice in DataTypeChoices
        }:
            raise ValueError("Unsupported column data type")
        field = item.get("span_field") or name
        if not isinstance(field, str) or field not in supported_fields:
            raise ValueError("Invalid source field")
        names.append(name)
    if len(names) != len(set(names)):
        raise ValueError("Column names must be unique")
