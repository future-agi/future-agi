"""Sampled routing shared by queue and project automation APIs.

No async dispatch is treated as a successful dataset write. The caller holds the
rule lock; dataset rows, cells, receipts and counters commit in that transaction.
"""

import hashlib
import json
from dataclasses import asdict
from typing import Any, cast
from uuid import UUID

import structlog
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q

from model_hub.models.annotation_queues import AutomationRuleReceipt
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.dataset_updated_time import mark_dataset_updated
from tracer.models.project import Project

logger = structlog.get_logger(__name__)


class AutomationScopeError(ValueError):
    pass


class AutomationTimeLimitError(ValueError):
    """A run that reached its time limit; its text is shown to the user."""


SCAN_PAGE_SIZE = 1000
# A rule that did not finish is due again within the hour.
SCAN_PROGRESS_TTL_SECONDS = 7 * 24 * 60 * 60

# Destinations bound to a source project rather than an annotation queue.
PROJECT_DESTINATIONS = ("dataset", "webhook", "add_tags")


def project_workspace(project):
    from model_hub.utils.annotation_queue_helpers import _queue_scope_workspace

    # Project and queue share the same organization/workspace ownership contract.
    return _queue_scope_workspace(project)


def project_actor(project, user):
    if user is None or not getattr(user, "pk", None):
        return None
    actor = get_user_model().objects.filter(pk=user.pk, is_active=True).first()
    workspace = project_workspace(project)
    if actor and workspace and actor.can_write_to_workspace(workspace):
        return actor
    return None


def rule_actor(rule, user):
    from model_hub.utils.annotation_queue_helpers import _automation_rule_actor

    if rule.queue_id:
        return _automation_rule_actor(rule.queue, user)
    if rule.destination in PROJECT_DESTINATIONS and rule.project_id:
        return project_actor(rule.project, user)
    return None


def resolve_project_scope(rule, user):
    """Re-prove the live source project, workspace, queue and actor."""
    from model_hub.utils.annotation_queue_helpers import (
        automation_rule_scope_is_allowed,
    )

    scope = (rule.conditions or {}).get("scope") or {}
    project_id = rule.project_id or scope.get("project_id")
    if not project_id and rule.queue_id:
        project_id = rule.queue.project_id
    if not project_id or (
        scope.get("project_id") and str(scope["project_id"]) != str(project_id)
    ):
        raise AutomationScopeError("A matching source project is required.")
    project = Project.no_workspace_objects.filter(
        pk=project_id,
        organization_id=rule.organization_id,
        deleted=False,
    ).first()
    workspace = project_workspace(project) if project else None
    if not project or not workspace or not project_actor(project, user):
        raise AutomationScopeError("Source project is unavailable or not writable.")
    if rule.queue_id:
        if (
            rule.queue.deleted
            or rule.queue.organization_id != rule.organization_id
            or not automation_rule_scope_is_allowed(
                rule.queue,
                rule.source_type,
                {"scope": {"project_id": str(project.pk)}},
                user=user,
                require_actor=True,
            )
        ):
            raise AutomationScopeError("Queue and source must share a workspace.")
        if (
            not rule.queue.is_default
            and rule.queue.project_id
            and rule.queue.project_id != project.pk
        ):
            raise AutomationScopeError("Source must match the queue's project.")
        if not rule_actor(rule, user):
            raise AutomationScopeError("Only queue managers can manage attached rules.")
    if rule.source_type not in ("trace", "observation_span"):
        raise AutomationScopeError("Project actions require traces or spans.")
    if set(scope) - {"project_id", "is_voice_call", "remove_simulation_calls"}:
        raise AutomationScopeError("Project actions require a project scope.")
    if (rule.conditions or {}).get("rules"):
        raise AutomationScopeError("Project actions use the canonical Observe filter.")
    return project, workspace


def source_project_q(project) -> Q:
    """Rules whose source project is ``project``.

    Queryset form of ``resolve_project_scope`` (project destinations) and of
    the queue-rule scoping in ``_evaluate_filter_mode_rule``; keep them in step.
    A rule the runtime refuses is listed under the project that owns it.
    """
    from model_hub.utils.annotation_queue_helpers import _queue_source_workspace_q

    pid = project.id
    # The runtime treats a missing, JSON null or empty scope id as absent.
    no_scope = (
        Q(conditions__scope__project_id__isnull=True)
        | Q(conditions__scope__project_id=None)
        | Q(conditions__scope__project_id="")
    )
    via_scope = Q(conditions__scope__project_id=str(pid)) & _queue_source_workspace_q(
        project_workspace(project), "queue__workspace"
    )
    via_queue = no_scope & Q(queue__project_id=pid)
    # A non-default queue bound to a project always runs against that project.
    bound_queue = Q(queue__is_default=False, queue__project_id=pid)
    open_queue = Q(queue__isnull=False) & (
        Q(queue__is_default=True) | Q(queue__project_id__isnull=True)
    )
    from_queue = bound_queue | (open_queue & (via_scope | via_queue))
    return cast(
        Q,
        (Q(destination="queue") & from_queue)
        | (
            ~Q(destination="queue")
            & (Q(project_id=pid) | (Q(project__isnull=True) & from_queue))
        ),
    )


def resolve_destination_scope(rule, user):
    """Re-prove live source, destination, workspace and actor before each run."""
    from model_hub.utils.annotation_queue_helpers import _queue_source_workspace_q

    project, workspace = resolve_project_scope(rule, user)
    dataset = Dataset.no_workspace_objects.filter(
        _queue_source_workspace_q(workspace),
        pk=rule.dataset_id,
        organization_id=rule.organization_id,
        deleted=False,
    ).first()
    if not dataset:
        raise AutomationScopeError(
            "Destination dataset is unavailable in this workspace."
        )
    validate_mapping(dataset, rule.column_span_mapping)
    return project, dataset, workspace


def validate_mapping(dataset, mapping):
    if not isinstance(mapping, list) or not mapping or len(mapping) > 200:
        raise AutomationScopeError("Map at least one dataset column (maximum 200).")
    ids = []
    for item in mapping:
        if (
            not isinstance(item, dict)
            or set(item) - {"column_id", "span_field"}
            or not item.get("column_id")
            or item.get("span_field") not in ("input", "output")
        ):
            raise AutomationScopeError("Map dataset columns to span input or output.")
        ids.append(str(item["column_id"]))
    if len(set(ids)) != len(ids):
        raise AutomationScopeError("Each dataset column may only be mapped once.")
    columns = {
        str(pk)
        for pk in Column.no_workspace_objects.filter(
            dataset=dataset,
            deleted=False,
            pk__in=ids,
        ).values_list("pk", flat=True)
    }
    if columns != set(ids):
        raise AutomationScopeError(
            "Mapped columns must belong to the destination dataset."
        )


def sample_rule_ids(rule, ids):
    """Use exactly the eval selector's cityHash64(rule ID, public item ID) policy."""
    from tracer.selectors.eval_tasks.continuous_candidates import sample_public_ids
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    ids = list(dict.fromkeys(str(value) for value in ids))
    if rule.sampling_rate >= 100:
        return ids
    if rule.sampling_rate <= 0 or not ids:
        return []
    return list(
        sample_public_ids(
            V2AnalyticsQueryService(),
            ids,
            salt=str(rule.pk),
            sampling_rate=rule.sampling_rate,
            deadline_seconds=10,
        )
    )


def _scan_progress_key(rule, source_scope, selection):
    """One place per rule and selection: an edited filter starts from the top."""
    from model_hub.services.bulk_selection import filters_depend_on_user

    filters = selection.get("filters") or []
    user = selection.get("user")
    identity = json.dumps(
        [
            rule.source_type,
            str(source_scope),
            filters,
            bool(selection.get("is_voice_call")),
            bool(selection.get("remove_simulation_calls")),
            str(user.pk) if user and filters_depend_on_user(filters) else "",
        ],
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(identity.encode()).hexdigest()
    return f"automation_rule_scan:{rule.pk}:{digest}"


def _take_scan_progress(key):
    """Where the last run stopped and what it had found, taken out of the store.

    Taking it makes sure that a run which fails for another reason is followed
    by one from the top. The store may forget: that costs a repeated read, and
    never an item, because only a receipt settles one.
    """
    from tracer.services.clickhouse.list_cursor import ListCursor

    try:
        kept = cache.get(key)
        if not kept:
            return None, {}
        cache.delete(key)
        return ListCursor(**kept["cursor"]), dict.fromkeys(kept["ids"])
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "automation_rule_scan_progress_unreadable", error_type=type(exc).__name__
        )
        return None, {}


def _keep_scan_progress(key, cursor, selected) -> bool:
    try:
        cache.set(
            key,
            {"cursor": asdict(cursor), "ids": list(selected)},
            timeout=SCAN_PROGRESS_TTL_SECONDS,
        )
        return cache.get(key) is not None
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "automation_rule_scan_progress_not_kept", error_type=type(exc).__name__
        )
        return False


def resolve_unreceipted_ids(rule, source_scope, resolver, *, cap, **kwargs):
    """Prove a complete post-receipt selection using bounded, resumable pages.

    Receipt history never enters the selector's finite prefix budget or memory.
    Check only the current page in Postgres, retaining at most cap+1 new IDs.
    A cursor freezes the source window and preserves checkpoint-only progress;
    its cumulative raw count is NOT the number of unreceipted matches. No caller
    may write until the scan completes or the post-receipt overflow is proven.
    A scan that reaches its time limit first is kept for the rule's next run.
    """
    from django.conf import settings

    from model_hub.services.bulk_selection import (
        BulkSelectionAmbiguousIdentity,
        BulkSelectionReadIncomplete,
        ResolveResult,
        read_ran_out_of_budget,
    )
    from model_hub.utils.annotation_queue_helpers import (
        AUTOMATION_RULE_CONTINUES_ERROR,
        AUTOMATION_RULE_TIME_LIMIT_ERROR,
    )
    from tracer.services.clickhouse.read_budget import ReadDeadline

    deadline = ReadDeadline.start(
        getattr(settings, "BULK_SELECTION_DEADLINE_MS", 30_000)
    )
    # Never pass lifetime exclusions, including from a legacy caller.
    kwargs.pop("exclude_ids", None)
    progress_key = _scan_progress_key(rule, source_scope, kwargs)
    cursor, selected = _take_scan_progress(progress_key)
    if selected:
        # Another filter of this rule may have settled a kept item meanwhile.
        for sid in AutomationRuleReceipt.objects.filter(
            rule=rule,
            source_type=rule.source_type,
            source_scope=str(source_scope),
            source_id__in=list(selected),
        ).values_list("source_id", flat=True):
            selected.pop(sid, None)
    resumed_from = cursor
    while True:
        try:
            deadline.remaining_ms(floor_ms=1)
            result = resolver(
                **kwargs,
                cap=min(cap, SCAN_PAGE_SIZE),
                exclude_ids=set(),
                resumable=True,
                cursor=cursor,
                deadline=deadline,
            )
        except Exception as exc:
            if not read_ran_out_of_budget(exc):
                raise
            # Without a step forward the kept position would only fail again.
            if cursor != resumed_from and _keep_scan_progress(
                progress_key, cursor, selected
            ):
                raise AutomationTimeLimitError(AUTOMATION_RULE_CONTINUES_ERROR) from exc
            raise AutomationTimeLimitError(AUTOMATION_RULE_TIME_LIMIT_ERROR) from exc
        continuation = getattr(result, "continuation", None)
        if continuation is not None and continuation == cursor:
            raise BulkSelectionReadIncomplete("automation_selection_cursor_stalled")
        ids = [str(sid) for sid in result.ids]
        receipted = (
            set(
                AutomationRuleReceipt.objects.filter(
                    rule=rule,
                    source_type=rule.source_type,
                    source_scope=str(source_scope),
                    source_id__in=ids,
                ).values_list("source_id", flat=True)
            )
            if ids
            else set()
        )
        for sid in ids:
            if sid not in receipted:
                # The selector rejects ambiguous bare span IDs within a page;
                # preserve that guard when the same ID crosses page boundaries.
                if rule.source_type == "observation_span" and sid in selected:
                    raise BulkSelectionAmbiguousIdentity("ambiguous_span_identity")
                selected[sid] = None
                if len(selected) > cap:
                    return ResolveResult(
                        ids=cast(list[UUID | str], list(selected)[:cap]),
                        total_matching=cap + 1,
                        truncated=True,
                    )
        if continuation is None:
            seen_rows = cursor.seen_rows if cursor is not None else 0
            if getattr(
                result, "truncated", False
            ) or result.total_matching > seen_rows + len(ids):
                raise BulkSelectionReadIncomplete("automation_selection_incomplete")
            return ResolveResult(
                ids=list(selected), total_matching=len(selected), truncated=False
            )
        cursor = continuation


def record_receipts(rule, ids, project_id):
    from model_hub.utils.annotation_queue_helpers import _record_automation_receipts

    _record_automation_receipts(rule, ids, project_id)


def write_dataset_spans(span_ids, dataset, mapping, project):
    """Connection-safe, synchronous input/output import using the canonical mapper.

    The legacy process_spans_chunk_task closes connections in its finally block,
    so .run cannot nest in a receipt transaction. Reuse its scoped export and
    cell-value mapper here, without copying its task/connection management. This
    is independently runnable; it does not depend on another branch's helper.
    """
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.tasks import dataset as mapper

    validate_mapping(dataset, mapping)
    span_ids = list(dict.fromkeys(str(value) for value in span_ids))
    by_id = {}
    with get_reader() as reader:
        for start in range(0, len(span_ids), mapper.CH_EXPORT_READ_BATCH_SIZE):
            chunk = span_ids[start : start + mapper.CH_EXPORT_READ_BATCH_SIZE]
            # Export groups by public span ID. Reject an ambiguous ID rather
            # than copying a different trace's payload and receipting success.
            identities = reader.list_by_ids(
                chunk,
                project_id=str(project.pk),
                org_id=str(project.organization_id),
                include_heavy=False,
                columns=["id", "trace_id"],
            )
            traces_by_id: dict[str, Any] = {}
            for identity in identities:
                traces_by_id.setdefault(str(identity["id"]), set()).add(
                    str(identity["trace_id"])
                )
            if set(traces_by_id) != set(chunk) or any(
                len(traces) != 1 for traces in traces_by_id.values()
            ):
                raise ValueError(
                    "Selected spans are unavailable or ambiguous in this project."
                )
            by_id.update(
                mapper._export_span_rows(
                    reader,
                    chunk,
                    mapper._mapped_span_fields(mapping),
                    project_id=str(project.pk),
                    org_id=str(project.organization_id),
                )
            )
    if set(span_ids) != set(by_id):
        raise ValueError("One or more selected spans are unavailable in this project.")
    last_order = (
        Row.all_objects.filter(dataset=dataset)
        .order_by("-order")
        .values_list("order", flat=True)
        .first()
    )
    start_order = 0 if last_order is None else last_order + 1
    # Offloaded media lands in cells as data URIs, never as tokens.
    from tracer.utils.media_offload import resolve_media

    spans = {sid: resolve_media(by_id[sid], project.pk) for sid in span_ids}
    # The same cell texts as an import by hand.
    column_types = mapper._column_data_types(mapping)
    json_text = (
        "json" in column_types.values()
        and mapper._rejecting_dataset(dataset.pk) is not None
    )
    written = [
        [
            mapper._serialize_cell_value(
                mapper._export_span_field_value(spans[sid], item["span_field"]),
                data_type=column_types.get(str(item["column_id"])),
                field_name=item["span_field"],
                json_text=json_text,
            )
            for item in mapping
        ]
        for sid in span_ids
    ]
    # Nobody is there to correct a row: one the dataset's schema refuses is
    # left out, and the rule's other rows are still added.
    mismatches = mapper._schema_mismatches(dataset.pk, mapping, written)
    if mismatches:
        logger.warning(
            "automation_rule_rows_out_of_schema",
            dataset_id=str(dataset.pk),
            count=len(mismatches),
            reasons=list(mismatches.values())[:3],
        )
        written = [row for i, row in enumerate(written) if i not in mismatches]
    rows = Row.no_workspace_objects.bulk_create(
        [
            Row(dataset=dataset, order=start_order + index)
            for index in range(len(written))
        ]
    )
    cells = [
        Cell(dataset=dataset, row=row, column_id=item["column_id"], value=value)
        for row, values in zip(rows, written, strict=True)
        for item, value in zip(mapping, values, strict=True)
    ]
    Cell.no_workspace_objects.bulk_create(cells, batch_size=1000)
    if rows:
        mark_dataset_updated(dataset.pk)
    return {
        "rows_created": len(rows),
        "cells_created": len(cells),
        "row_ids": [str(row.pk) for row in rows],
        "left_out": len(mismatches),
    }


def select_unreceipted(rule, project, workspace, user, cap):
    """The rule's canonical Observe filter over its project, minus receipts."""
    from model_hub.services import bulk_selection
    from model_hub.utils.annotation_queue_helpers import _normalize_filter_payload

    scope = (rule.conditions or {}).get("scope") or {}
    resolver = (
        bulk_selection.resolve_filtered_trace_ids
        if rule.source_type == "trace"
        else bulk_selection.resolve_filtered_span_ids
    )
    kwargs = {
        "project_id": project.pk,
        "organization": rule.organization,
        "workspace": workspace,
        "user": user,
        "cap": cap,
        "filters": _normalize_filter_payload(
            (rule.conditions or {}).get("filter") or []
        ),
    }
    if rule.source_type == "trace":
        kwargs.update(
            is_voice_call=bool(scope.get("is_voice_call", False)),
            remove_simulation_calls=bool(scope.get("remove_simulation_calls", False)),
        )
    return resolve_unreceipted_ids(rule, project.pk, resolver, **kwargs)


def evaluate_dataset_rule(rule, user, *, dry_run=False, cap=10000):
    from model_hub.services import bulk_selection
    from model_hub.utils.annotation_queue_helpers import (
        _CH_TRACE_ID_BATCH,
        AUTOMATION_RULE_MATCH_LIMIT_ERROR,
        _automation_rule_filter_error_message,
        _automation_scope_refusal,
        _queue_source_workspace_q,
        _update_rule_stats,
    )
    from tracer.services.clickhouse.read_budget import (
        is_clickhouse_api_read_unavailable_error,
    )

    try:
        project, dataset, workspace = resolve_destination_scope(rule, user)
    except (AutomationScopeError, ValueError, TypeError):
        return _automation_scope_refusal(rule)
    if not rule.enabled:
        return {"matched": 0, "added": 0, "duplicates": 0}
    if rule.sampling_rate == 0:
        if not dry_run:
            _update_rule_stats(rule, 0)
        return {"matched": 0, "sampled": 0, "added": 0, "duplicates": 0}
    left_out = 0
    try:
        result = select_unreceipted(rule, project, workspace, user, cap)
        if result.total_matching > len(result.ids):
            return {
                "matched": result.total_matching,
                "added": 0,
                "duplicates": 0,
                "truncated": True,
                "error": AUTOMATION_RULE_MATCH_LIMIT_ERROR,
            }
        # The page-local receipt check also handles cached selector results.
        selected = sample_rule_ids(rule, result.ids)
        if dry_run:
            return {
                "matched": result.total_matching,
                "sampled": len(selected),
                "added": 0,
                "duplicates": 0,
            }
        if selected:
            with transaction.atomic():
                # Serialize row ordering with other automation imports of this dataset.
                dataset = Dataset.no_workspace_objects.select_for_update(
                    of=("self",)
                ).get(
                    _queue_source_workspace_q(workspace),
                    pk=dataset.pk,
                    organization_id=rule.organization_id,
                    deleted=False,
                )
                span_ids = selected
                if rule.source_type == "trace":
                    from tracer.services.clickhouse.v2 import get_reader

                    # A run selects up to ``cap`` traces; that many ids inlined
                    # into one statement exceed ClickHouse's max_query_size.
                    # Keep only the ids: a root also carries its input/output.
                    root_ids: dict[str, None] = {}
                    found_traces: set[str] = set()
                    with get_reader() as reader:
                        for start in range(0, len(selected), _CH_TRACE_ID_BATCH):
                            for root in reader.roots_by_trace_ids(
                                selected[start : start + _CH_TRACE_ID_BATCH],
                                project_id=str(project.pk),
                                org_id=str(rule.organization_id),
                            ):
                                found_traces.add(str(root.trace_id))
                                root_ids[str(root.id)] = None
                    if found_traces != set(selected):
                        raise ValueError(
                            "One or more selected traces are unavailable in this project."
                        )
                    span_ids = list(root_ids)
                    if len(span_ids) > cap:
                        raise ValueError(AUTOMATION_RULE_MATCH_LIMIT_ERROR)
                left_out = write_dataset_spans(
                    span_ids, dataset, rule.column_span_mapping, project
                )["left_out"]
                record_receipts(rule, selected, project.pk)
    except Exception as exc:
        # Expected read/identity failures surface after the write savepoint has
        # rolled back; driver text stays out of the public result.
        if not isinstance(
            exc,
            (
                bulk_selection.BulkSelectionReadIncomplete,
                bulk_selection.BulkSelectionAmbiguousIdentity,
                TimeoutError,
                ValueError,
            ),
        ) and not is_clickhouse_api_read_unavailable_error(exc):
            raise
        logger.warning(
            "automation_rule_dataset_destination_failed",
            rule_id=str(rule.pk),
            error_type=type(exc).__name__,
        )
        return {
            "matched": 0,
            "added": 0,
            "duplicates": 0,
            "error": _automation_rule_filter_error_message(exc),
        }
    _update_rule_stats(rule, len(selected))
    return {
        "matched": result.total_matching,
        "sampled": len(selected),
        "added": max(0, len(selected) - left_out),
        "duplicates": 0,
    }
