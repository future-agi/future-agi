"""Sampled routing shared by queue and project automation APIs.

No async dispatch is treated as a successful dataset write. The caller holds the
rule lock; dataset rows, cells, receipts and counters commit in that transaction.
"""

import hashlib
import json
from dataclasses import asdict, dataclass, field
from itertools import chain
from typing import Any, NamedTuple, cast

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


# Matches read from a bulk selector at a time while a rule looks for new items.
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


def rule_sampling_rate(rule) -> float:
    """The rule's sampling rate as a percentage from 0 to 100.

    A rate that is not set is the model default, 100. Any other value that is
    not a finite number from 0 to 100 gives 0, so the rule routes nothing.
    """
    rate = getattr(rule, "sampling_rate", None)
    if rate is None:
        return 100.0
    # ``type`` and not ``isinstance``: a bool is an int, but not a rate.
    if type(rate) in (int, float) and 0 <= rate <= 100:
        return float(rate)
    logger.warning(
        "automation_rule_sampling_rate_invalid",
        rule_id=str(rule.pk),
        value_type=type(rate).__name__,
    )
    return 0.0


def sample_rule_ids(rule, ids):
    """Use exactly the eval selector's cityHash64(rule ID, public item ID) policy."""
    from tracer.selectors.eval_tasks.continuous_candidates import sample_public_ids
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    ids = list(dict.fromkeys(str(value) for value in ids))
    rate = rule_sampling_rate(rule)
    if rate >= 100:
        return ids
    if rate <= 0 or not ids:
        return []
    sampled = set(
        sample_public_ids(
            V2AnalyticsQueryService(),
            ids,
            salt=str(rule.pk),
            sampling_rate=rate,
            deadline_seconds=10,
        )
    )
    # The sample comes back sorted by ID; keep the selection's own order.
    return [source_id for source_id in ids if source_id in sampled]


def _scan_progress_key(rule, source_scope, selection):
    """One place per rule and selection: an edited filter starts from the top.

    So does an edited sampling rate, as only sampled items are kept.
    """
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
            rule_sampling_rate(rule),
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
            return None, []
        cache.delete(key)
        return ListCursor(**kept["cursor"]), list(kept["ids"])
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "automation_rule_scan_progress_unreadable", error_type=type(exc).__name__
        )
        return None, []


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


@dataclass
class RuleBatch:
    """The items one run routes, with counts over the matches it looked at."""

    ids: list[Any] = field(default_factory=list)
    matched: int = 0
    sampled: int = 0
    duplicates: int = 0
    # More matches may be waiting; the next run looks for them.
    truncated: bool = False


def iter_match_pages(resolver, *, cap, start=None, on_time_limit=None, **kwargs):
    """Yield a bulk selector's matches as pages of IDs, newest first.

    The cursor freezes the source window and keeps checkpoint-only progress. All
    pages share one read deadline, and only the current page is held in memory.

    ``start`` is the cursor of an earlier scan to go on from. When a read runs
    out of time, ``on_time_limit`` gets the cursor of the page that was not read
    and the error; it may raise its own error instead.
    """
    from django.conf import settings

    from model_hub.services.bulk_selection import (
        BulkSelectionReadIncomplete,
        read_ran_out_of_budget,
    )
    from tracer.services.clickhouse.read_budget import ReadDeadline

    deadline = ReadDeadline.start(
        getattr(settings, "BULK_SELECTION_DEADLINE_MS", 30_000)
    )
    cursor = start
    while True:
        try:
            deadline.remaining_ms(floor_ms=1)
            result = resolver(
                **kwargs,
                cap=min(cap, SCAN_PAGE_SIZE),
                # Routed items are skipped page by page: an exclusion list of all
                # of them would outgrow the selector's finite prefix budget.
                exclude_ids=set(),
                resumable=True,
                cursor=cursor,
                deadline=deadline,
            )
        except Exception as exc:
            if on_time_limit is not None and read_ran_out_of_budget(exc):
                on_time_limit(cursor, exc)
            raise
        ids = [str(source_id) for source_id in result.ids]
        yield ids
        continuation = result.continuation
        if continuation is None:
            seen_rows = cursor.seen_rows if cursor is not None else 0
            if result.truncated or result.total_matching > seen_rows + len(ids):
                raise BulkSelectionReadIncomplete("automation_selection_incomplete")
            return
        if continuation == cursor:
            raise BulkSelectionReadIncomplete("automation_selection_cursor_stalled")
        cursor = continuation


def select_rule_batch(rule, pages, route_page, *, cap):
    """Keep at most ``cap`` items that ``rule`` still has to route.

    ``route_page`` takes one page of matches and returns how many of them count
    as matched, the sampled ones, and the sampled ones not routed yet. Only the
    last group uses up ``cap``, so matches from earlier runs and sampled-out
    matches never stop a recurring rule.

    When a read limit ends the scan early, the batch holds what the complete
    pages gave: each of its items is a checked match. A scan that ends before it
    saw any match raises.
    """
    from model_hub.services.bulk_selection import (
        BulkSelectionAmbiguousIdentity,
        BulkSelectionReadIncomplete,
    )
    from tracer.selectors.eval_tasks.continuous_candidates import (
        ContinuousCandidateReadError,
    )

    batch = RuleBatch()
    selected: dict[Any, None] = {}
    examined = 0
    try:
        for page in pages:
            matched, sampled, unrouted = route_page(page)
            batch.matched += matched
            batch.sampled += len(sampled)
            batch.duplicates += len(sampled) - len(unrouted)
            for item in unrouted:
                if item in selected:
                    # The selector rejects ambiguous bare span IDs within a page;
                    # keep that guard when one ID is on two pages.
                    if rule.source_type == "observation_span":
                        raise BulkSelectionAmbiguousIdentity("ambiguous_span_identity")
                    continue
                if len(selected) >= cap:
                    batch.truncated = True
                    break
                selected[item] = None
            examined += len(page)
            if batch.truncated:
                break
    except (
        BulkSelectionReadIncomplete,
        ContinuousCandidateReadError,
        TimeoutError,
    ) as exc:
        if not examined:
            raise
        batch.truncated = True
        logger.warning(
            "automation_rule_scan_stopped_early",
            rule_id=str(rule.pk),
            examined=examined,
            selected=len(selected),
            error_type=type(exc).__name__,
        )
    batch.ids = list(selected)
    return batch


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
    """One batch of the rule's Observe matches: sampled and without a receipt.

    Matches with a receipt are left out of ``matched`` as well. A scan that
    reaches its time limit routes nothing; the rule's next run goes on with it.
    """
    from model_hub.services import bulk_selection
    from model_hub.utils.annotation_queue_helpers import (
        AUTOMATION_RULE_CONTINUES_ERROR,
        AUTOMATION_RULE_TIME_LIMIT_ERROR,
        _normalize_filter_payload,
    )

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
        "filters": _normalize_filter_payload(
            (rule.conditions or {}).get("filter") or []
        ),
    }
    if rule.source_type == "trace":
        kwargs.update(
            is_voice_call=bool(scope.get("is_voice_call", False)),
            remove_simulation_calls=bool(scope.get("remove_simulation_calls", False)),
        )

    progress_key = _scan_progress_key(rule, project.pk, kwargs)
    resumed_from, kept = _take_scan_progress(progress_key)
    found: dict[str, None] = {}

    def route_page(ids):
        receipted = set(
            AutomationRuleReceipt.objects.filter(
                rule=rule,
                source_type=rule.source_type,
                source_scope=str(project.pk),
                source_id__in=ids,
            ).values_list("source_id", flat=True)
        )
        unreceipted = [source_id for source_id in ids if source_id not in receipted]
        sampled = sample_rule_ids(rule, unreceipted)
        found.update(dict.fromkeys(sampled))
        return len(unreceipted), sampled, sampled

    def keep_for_next_run(cursor, exc):
        # Without a step forward the kept position would only fail again.
        if cursor != resumed_from and _keep_scan_progress(progress_key, cursor, found):
            raise AutomationTimeLimitError(AUTOMATION_RULE_CONTINUES_ERROR) from exc
        raise AutomationTimeLimitError(AUTOMATION_RULE_TIME_LIMIT_ERROR) from exc

    pages = iter_match_pages(
        resolver,
        cap=cap,
        start=resumed_from,
        on_time_limit=keep_for_next_run,
        **kwargs,
    )
    # The kept items come first, as a page of their own: another filter of this
    # rule may have settled some of them meanwhile.
    return select_rule_batch(
        rule, chain([kept] if kept else [], pages), route_page, cap=cap
    )


class RootSpan(NamedTuple):
    """The ids of a trace's root span."""

    trace_id: str
    id: str


def _root_spans_within_cap(roots, trace_ids, cap):
    """The traces whose root spans fit together in ``cap``, and those spans.

    A trace can have several root spans and each becomes a dataset row, so a
    full batch of traces can need more rows than one run may write.
    """
    spans_by_trace: dict[str, list[str]] = {}
    for span in roots:
        spans_by_trace.setdefault(str(span.trace_id), []).append(str(span.id))
    kept: list[str] = []
    span_ids: dict[str, None] = {}
    for trace_id in trace_ids:
        added = {sid for sid in spans_by_trace[trace_id] if sid not in span_ids}
        if len(span_ids) + len(added) > cap:
            continue
        kept.append(trace_id)
        span_ids.update(dict.fromkeys(spans_by_trace[trace_id]))
    return kept, list(span_ids)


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
    if rule_sampling_rate(rule) <= 0:
        if not dry_run:
            _update_rule_stats(rule, 0)
        return {"matched": 0, "sampled": 0, "added": 0, "duplicates": 0}
    left_out = 0
    try:
        batch = select_unreceipted(rule, project, workspace, user, cap)
        selected, truncated = batch.ids, batch.truncated
        if dry_run:
            out = {
                "matched": batch.matched,
                "sampled": len(selected),
                "added": 0,
                "duplicates": 0,
            }
            if truncated:
                out["truncated"] = True
            return out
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
                    roots: list[RootSpan] = []
                    with get_reader() as reader:
                        for start in range(0, len(selected), _CH_TRACE_ID_BATCH):
                            for root in reader.roots_by_trace_ids(
                                selected[start : start + _CH_TRACE_ID_BATCH],
                                project_id=str(project.pk),
                                org_id=str(rule.organization_id),
                            ):
                                roots.append(RootSpan(str(root.trace_id), str(root.id)))
                    if {root.trace_id for root in roots} != set(selected):
                        raise ValueError(
                            "One or more selected traces are unavailable in this project."
                        )
                    span_ids = list(dict.fromkeys(root.id for root in roots))
                    if len(span_ids) > cap:
                        selected, span_ids = _root_spans_within_cap(
                            roots, selected, cap
                        )
                        if not selected:
                            raise ValueError(AUTOMATION_RULE_MATCH_LIMIT_ERROR)
                        truncated = True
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
    out = {
        "matched": batch.matched,
        "sampled": len(selected),
        "added": max(0, len(selected) - left_out),
        "duplicates": 0,
    }
    if truncated:
        out["truncated"] = True
    return out
