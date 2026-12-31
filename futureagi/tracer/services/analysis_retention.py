"""Retire analysis copies with their source data, across all workspaces.

A report's quotations and categories cannot be safely separated from one
expired source, so the whole affected report is retired. Unrelated reports
remain intact. A later run of the same report goes by the text it read itself,
not by the older run whose categories it reuses or with which it is compared.
Work is bounded by runs/tasks; source data is never scanned.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterator
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID

import structlog
from django.db import connection, transaction
from django.db.models import BooleanField, Count, Exists, F, Min, OuterRef, Q
from django.db.models.expressions import RawSQL
from django.utils import timezone

from tfc.retention_switch import in_time
from tfc.routers import primary_required
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.insights import (
    InsightConfig,
    InsightRun,
    InsightUnit,
    InsightUnitType,
)
from tracer.models.instant_eval import InstantEvalRow, InstantEvalRun

if TYPE_CHECKING:
    from tracer.models.project import Project

logger = structlog.get_logger(__name__)
BATCH_SIZE = 200
POLICY_UNREAD = object()
# A unit that was not read holds no copy of its source.
_NO_TEXT: dict[str, object] = {
    "content": "",
    "excerpt": "",
    "summary": "",
    "lens_answer": "",
    "label": "",
    "facets": {},
}
EXPIRED = "source_expired"
EXPIRED_MESSAGE = (
    "The report's source data expired or was deleted. Run it again over retained data."
)


class AnalysisSourceExpired(ValueError):
    pass


def source_time(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if timezone.is_naive(value) else value


def oldest_source(*values: datetime | None) -> datetime | None:
    known = [value for value in values if value is not None]
    return min(known) if known else None


def require_retained_source(
    organization_id, started_at: datetime | None, *, cutoff=POLICY_UNREAD
) -> None:
    """Fail closed before storing a copy under a finite Cloud retention policy."""
    from tfc.ee_gates import trace_retention_cutoff

    if cutoff is POLICY_UNREAD:
        cutoff = trace_retention_cutoff(organization_id)
    if cutoff is not None and (started_at is None or started_at < cutoff):
        raise AnalysisSourceExpired(EXPIRED_MESSAGE)


def _own_source_times(run_ids) -> dict[UUID, datetime | None]:
    """When the oldest text that each run read itself arrived, from the
    timestamps copied into its units, never run.created_at.

    ``InsightRun.source_created_at`` can be older: a run takes over the date of
    the run whose categories it reuses and of the one it is compared with.

    Only an explicit source arrival is valid; event time/first_seen and run
    creation time must not extend or prematurely shorten source retention. The
    time of a call is its arrival. A run without any text, or with text of
    unknown arrival, has None.
    """
    times: dict[UUID, datetime | None] = {}
    for run_id, unit, time, arrival in (
        InsightUnit.objects.filter(run_id__in=run_ids)
        .exclude(**_NO_TEXT)
        .values_list("run_id", "run__unit", "time", "metrics__source_created_at")
        .iterator(chunk_size=BATCH_SIZE)
    ):
        stamp = source_time(time if unit == InsightUnitType.CALLS else arrival)
        if stamp is None or times.get(run_id, stamp) is None:
            times[run_id] = None
        else:
            times[run_id] = oldest_source(times.get(run_id), stamp)
    return {run_id: times.get(run_id) for run_id in run_ids}


@primary_required
def taxonomy_source_time(taxonomy: dict) -> datetime | None:
    source_id = (taxonomy or {}).get("source_run_id")
    if not source_id:
        return None
    origin = InsightRun._base_manager.using("default").filter(id=source_id).first()
    if origin is None or origin.deleted:
        raise AnalysisSourceExpired(EXPIRED_MESSAGE)
    return origin.source_created_at or _own_source_times([origin.id])[origin.id]


def _uuids(values) -> list[str]:
    valid = []
    for value in values:
        try:
            valid.append(str(UUID(str(value))))
        except (ValueError, TypeError, AttributeError):
            continue
    return list(dict.fromkeys(valid))


def source_generation(project_id) -> int:
    """Server-side project deletion epoch; persistence still requires a project."""
    from tracer.models.project import Project

    if not _uuids([project_id]):
        return 0
    return (
        Project._base_manager.using("default")
        .filter(pk=project_id)
        .values_list("analysis_source_generation", flat=True)
        .first()
        or 0
    )


def _session_aliases(session_ids) -> dict[str, str]:
    """Existing bounded remap reader; metadata only, never source span contents."""
    ids = _uuids(session_ids)
    if not ids:
        return {}
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        _, aliases = reader.resolve_ids("trace_session_id_remap", ids)
    return {**{value: value for value in ids}, **aliases}


def equivalent_session_ids(session_ids) -> set[str]:
    aliases = _session_aliases(session_ids)
    return {
        spelling
        for value in _uuids([*aliases, *aliases.values()])
        for spelling in (value, UUID(value).hex)
    }


def read_session_aliases(session_ids) -> dict[str, str]:
    """``{id: the id its session is stored under}`` for every session asked and
    the ids merged with it. A delete reads it before it locks anything, since
    ClickHouse can be slow. Empty when ClickHouse can't say: ``merged_ids``
    then names the sessions a retry has to finish."""
    try:
        return _session_aliases(session_ids)
    except Exception:
        # The source delete still succeeds during a ClickHouse outage.
        logger.warning("analysis_delete_session_identity_unavailable", exc_info=True)
        return {}


def merged_ids(session_ids, aliases: dict[str, str]) -> tuple[list[str], list[str]]:
    """``(ids, unchecked)`` of these sessions, from ``read_session_aliases``:
    every id they are stored under, those given among them, and the sessions
    whose other ids are not known."""
    given = [str(value) for value in session_ids]
    checked = [value for value in _uuids(given) if value in aliases]
    survivors = {aliases[value] for value in checked}
    merged = {value for value, survivor in aliases.items() if survivor in survivors}
    return (
        list(dict.fromkeys([*given, *sorted(merged | survivors)])),
        [value for value in _uuids(given) if value not in aliases],
    )


def stored_session_ids(session_ids) -> dict[str, list[str]]:
    """``{session: every id its spans can carry}``, its own and those merged
    with it, in one read. An id that is no UUID is left out. Raises when
    ClickHouse can't say."""
    given = [str(value) for value in session_ids if _uuids([value])]
    aliases = _session_aliases(given)
    return {value: _uuids(merged_ids([value], aliases)[0]) for value in given}


def deleted_source_ids(
    project_id, trace_ids=(), session_ids=(), *, sessions_resolved=False
) -> tuple[set[str], set[str]]:
    """Check existing deletion markers, not absence of legacy PG telemetry rows."""
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession, TraceSessionOverlay

    traces, sessions = set(), set()
    if not _uuids([project_id]):
        return traces, sessions
    with connection.cursor() as cursor:
        tables = [
            Trace._meta.db_table,
            TraceSession._meta.db_table,
            TraceSessionOverlay._meta.db_table,
        ]
        cursor.execute(
            "SELECT to_regclass(%s), to_regclass(%s), to_regclass(%s)", tables
        )
        present = {
            name
            for name, value in zip(tables, cursor.fetchone(), strict=True)
            if value is not None
        }
    requested_sessions = _uuids(session_ids)
    aliases = {}
    if (
        requested_sessions
        and not sessions_resolved
        and any(
            model._meta.db_table in present
            and model._base_manager.using("default")
            .filter(project_id=project_id, deleted=True)
            .exists()
            for model in (TraceSession, TraceSessionOverlay)
        )
    ):
        try:
            aliases = _session_aliases(requested_sessions)
        except Exception as exc:
            raise AnalysisSourceExpired(
                "Deleted source identities could not be checked. Please retry."
            ) from exc
    checked_sessions = _uuids([*requested_sessions, *aliases, *aliases.values()])
    for model, field, ids, target in (
        (Trace, "id", _uuids(trace_ids), traces),
        (TraceSession, "id", checked_sessions, sessions),
        (TraceSessionOverlay, "trace_session_id", checked_sessions, sessions),
    ):
        if model._meta.db_table not in present:
            continue
        for start in range(0, len(ids), BATCH_SIZE):
            target.update(
                spelling
                for value in model._base_manager.using("default")
                .filter(
                    project_id=project_id,
                    deleted=True,
                    **{field + "__in": ids[start : start + BATCH_SIZE]},
                )
                .values_list(field, flat=True)
                for spelling in (str(value), UUID(str(value)).hex)
            )
    deleted_groups = {aliases.get(value, value) for value in _uuids(sessions)}
    for value in requested_sessions:
        if aliases.get(value, value) in deleted_groups:
            sessions.update((value, UUID(value).hex))
    return traces, sessions


def retained_spans(project_id, spans):
    spans = list(spans)
    traces, sessions = deleted_source_ids(
        project_id,
        (span.trace_id for span in spans),
        (span.trace_session_id for span in spans),
    )
    return [
        span
        for span in spans
        if str(span.trace_id) not in traces
        and str(span.trace_session_id) not in sessions
    ]


def require_retained_lineage(run, *, result=None) -> None:
    ids = {
        str(value)
        for value in (
            ((run.settings or {}).get("taxonomy") or {}).get("source_run_id"),
            (
                ((run.result if result is None else result) or {}).get("changes") or {}
            ).get("previous_run_id"),
        )
        if value
    }
    if ids and InsightRun._base_manager.using("default").filter(
        id__in=ids, organization_id=run.organization_id, deleted=False
    ).count() != len(ids):
        raise AnalysisSourceExpired(EXPIRED_MESSAGE)


def _forget_evidence(run_id) -> None:
    from tfc.ee_gates import forget_analysis_evidence

    try:
        forget_analysis_evidence(run_id)
    except Exception:
        logger.warning(
            "analysis_retention_evidence_cleanup_failed",
            run_id=str(run_id),
            exc_info=True,
        )


def _retire_insight(run_id, organization_id) -> bool:
    config_id = (
        InsightRun._base_manager.using("default")
        .filter(id=run_id, organization_id=organization_id)
        .values_list("config_id", flat=True)
        .first()
    )
    if config_id is None:
        return False
    # All operations which lock both follow config -> run (including Run again).
    with transaction.atomic():
        config = (
            InsightConfig._base_manager.select_for_update(of=("self",))
            .filter(id=config_id)
            .first()
        )
        if config is None:
            return False
        run = (
            InsightRun._base_manager.select_for_update(of=("self",))
            .filter(id=run_id, organization_id=organization_id)
            .first()
        )
        if run is None:
            return False
        now = timezone.now()
        # Soft delete only (cos-1202-ee-retention-soft-delete): the run is
        # marked deleted and its units stay; every unit read goes through a
        # live (deleted=False) run.
        InsightRun._base_manager.using("default").filter(id=run_id).update(
            deleted=True,
            deleted_at=now,
            updated_at=now,
            status="failed",
            stage="expired",
            result={},
            settings={},
            progress={"stage": "expired", "error_code": EXPIRED},
            error=EXPIRED_MESSAGE,
            finished_at=now,
            analysed_count=0,
        )
        origin = (config.taxonomy or {}).get("source_run_id")
        if config.taxonomy and (not origin or str(origin) == str(run_id)):
            config.taxonomy = {}
            config.save(update_fields=["taxonomy", "updated_at"])
        transaction.on_commit(partial(_forget_evidence, str(run_id)))
    return True


@primary_required
def retire_insight_runs(run_ids, *, organization_id) -> int:
    """Retire affected runs and reports that copied their taxonomy/comparison."""
    pending = deque(str(run_id) for run_id in run_ids)
    seen = set()
    retired = 0
    while pending:
        run_id = pending.popleft()
        if run_id in seen:
            continue
        seen.add(run_id)
        # Retire under the config lock BEFORE discovering children: a concurrent
        # classify start either commits before this lock (and is found below),
        # or observes the cleared/retired taxonomy and cannot inherit it.
        retired += int(_retire_insight(run_id, organization_id))
        dependants = (
            InsightRun._base_manager.using("default")
            .filter(organization_id=organization_id, deleted=False)
            .filter(
                Q(settings__taxonomy__source_run_id=run_id)
                | Q(result__changes__previous_run_id=run_id)
            )
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        for dependent_id in dependants.iterator(chunk_size=BATCH_SIZE):
            pending.append(str(dependent_id))
    return retired


@primary_required
def _retire_instant_task(task_id, *, organization_id) -> int:
    with transaction.atomic():
        run = (
            InstantEvalRun.objects.select_for_update(of=("self",))
            .filter(eval_task_id=task_id, organization_id=organization_id)
            .first()
        )
        already_deleted = (
            EvalTask._base_manager.filter(
                pk=task_id, project__organization_id=organization_id
            )
            .values_list("deleted", flat=True)
            .first()
        )
        if already_deleted is None:
            return 0
        now = timezone.now()
        # Read before updating: a run already ended by task deletion has its
        # cancel time, and its workflow was told to pause then.
        run_live = run is not None and run.cancelled_at is None
        if run is not None:
            ended = InstantEvalRun.objects.filter(pk=run.pk)
            ended.filter(cancelled_at__isnull=True).update(cancelled_at=now)
            ended.update(answers_version=F("answers_version") + 1)
        # Reads resolve the task before consulting a cache. Keeping a tombstone
        # also prevents a retry/resume from materializing the removed data again.
        # A task already deleted by a user keeps its original tombstone.
        if not already_deleted:
            EvalTask._base_manager.filter(pk=task_id, deleted=False).update(
                deleted=True,
                deleted_at=now,
                updated_at=now,
                status=EvalTaskStatus.DELETED,
                failure_reason=None,
            )
        # Soft delete only: rows and answers stay; every read resolves the
        # task (deleted=False) first.
        # A task deleted while its run stayed live may still have a workflow
        # writing rows, so pause it here as a live task is paused.
        if not already_deleted or run_live:
            from tracer.services.project_deletion import _pause_eval_task_workflows

            transaction.on_commit(partial(_pause_eval_task_workflows, [str(task_id)]))
    return 1


@primary_required
def retire_instant_tasks_for_spans(
    project: Project, sources: list[tuple[str, UUID]]
) -> None:
    """Match a span copy by its row ID and, when recorded, its source trace."""
    spans_by_trace: dict[UUID, list[str]] = defaultdict(list)
    for span_id, trace_id in sources:
        spans_by_trace[trace_id].append(span_id)

    copied = Q(
        Q(trace_id__isnull=True) | Q(trace_id=""),
        row_id__in=[span_id for span_id, _ in sources],
    )
    for trace_id, span_ids in spans_by_trace.items():
        copied |= Q(row_id__in=span_ids, trace_id__in=(str(trace_id), trace_id.hex))

    task_ids = (
        InstantEvalRow.objects.filter(
            copied, task__project_id=project.pk, task__deleted=False, unit="spans"
        )
        .order_by("task_id")
        .values_list("task_id", flat=True)
        .distinct()
    )
    for task_id in task_ids.iterator(chunk_size=BATCH_SIZE):
        _retire_instant_task(task_id, organization_id=project.organization_id)


@primary_required
def end_instant_runs(task_ids) -> list[str]:
    """End the Instant eval runs of eval tasks a user is deleting.

    ``task_ids`` are tasks the caller has already scoped to the request; call
    this in the transaction that deletes them, before the task rows change.
    As in retirement, each run is marked cancelled (an earlier cancel keeps
    its time) and its cached answers go stale, so no read serves them again.
    A run still pending or running has its workflow told to pause once the
    deletion commits; a finished or cancelled run has none left reading. Rows
    and answers stay, reachable only through the deleted task.

    Returns the ids of the tasks whose workflows are told to pause."""
    ids = _uuids(task_ids)
    if not ids:
        return []
    with transaction.atomic():
        # Lock the runs before the tasks change, as retirement does.
        runs = list(
            InstantEvalRun.objects.select_for_update(of=("self",))
            .filter(eval_task_id__in=ids)
            .order_by("pk")
            .values_list("pk", "eval_task_id", "cancelled_at")
        )
        if not runs:
            return []
        ended = InstantEvalRun.objects.filter(pk__in=[run[0] for run in runs])
        ended.filter(cancelled_at__isnull=True).update(cancelled_at=timezone.now())
        ended.update(answers_version=F("answers_version") + 1)
        live = [task_id for _, task_id, cancelled_at in runs if cancelled_at is None]
        active = EvalTask._base_manager.filter(
            pk__in=live,
            status__in=(EvalTaskStatus.PENDING, EvalTaskStatus.RUNNING),
        )
        paused = [str(task_id) for task_id in active.values_list("pk", flat=True)]
        if paused:
            from tracer.services.project_deletion import _pause_eval_task_workflows

            transaction.on_commit(partial(_pause_eval_task_workflows, paused))
    return paused


def _expired_instant_rows(organization_id, cutoff: datetime):
    # Rows stay after their task is marked deleted, so only live tasks are
    # candidates; that is also what ends the loop of the job.
    return (
        InstantEvalRow.objects.filter(task__project__organization_id=organization_id)
        .filter(task__deleted=False)
        .filter(Q(source_created_at__lt=cutoff) | Q(source_created_at__isnull=True))
    )


# The kinds that ``count_expired_analysis`` counts.
ANALYSIS_KINDS = (
    "insight_reports",
    "insight_reports_no_date",
    "insight_comparisons",
    "change_explanations",
    "topic_facts",
    "topic_quotes",
    "instant_evals",
)


@primary_required
def count_expired_analysis(
    *, organization_id, cutoff: datetime
) -> dict[str, tuple[int, datetime | None]]:
    """What ``expire_analysis_data`` would take at this moment, by its own
    selection: for each kind how many, and the date of the oldest. Changes
    nothing."""
    instant = _expired_instant_rows(organization_id, cutoff).aggregate(
        tasks=Count("task_id", distinct=True), oldest=Min("source_created_at")
    )
    dates = {
        run_id: date
        for run_id, date in in_time(_insights_to_date(organization_id, cutoff))
        if date is None or date < cutoff
    }
    dated = [date for date in dates.values() if date is not None]
    pairs = [
        arrived
        for page in in_time(_expired_why_explanations(organization_id, cutoff))
        for _, arrived in page
    ]
    facts = quotes = 0
    oldest_fact = None
    erasure = _topic_erasure()
    topics = in_time(_expired_topic_facts(organization_id, cutoff))
    for project_id, expired in topics:
        found = list(expired.values_list("unit_id", "started_at"))
        facts += len(found)
        oldest_fact = oldest_source(oldest_fact, *(started for _, started in found))
        if erasure is not None:
            quotes += erasure.count_quotes(project_id, [unit for unit, _ in found])
    compared = len(_compared_with_expired(organization_id, going=dates))
    counted = (
        (len(dated), oldest_source(*dated)),
        (len(dates) - len(dated), None),
        (compared, None),
        (len(pairs), oldest_source(*pairs)),
        (facts, oldest_fact),
        (quotes, None),
        (instant["tasks"], instant["oldest"]),
    )
    return dict(zip(ANALYSIS_KINDS, counted, strict=True))


def _plan_windows_enforced() -> bool:
    """Whether a window that comes from the billing plan may expire data."""
    try:
        from ee.usage.services.retention_policy import plan_windows_enforced
    except ImportError:
        return False
    return plan_windows_enforced()


@primary_required
def expire_analysis_data(*, organization_id, cutoff: datetime | None) -> dict[str, int]:
    """Use the same source cutoff as trace retention; None preserves unlimited.

    Expiring a Topics reading or a change explanation empties its text, which
    cannot be undone, and a cutoff does not say whether someone chose it or it
    comes from the billing plan. Both are therefore left as they are unless
    plan windows are enforced (``_plan_windows_enforced``). Deleting their
    source still retires them.

    While they are enforced, a change explanation whose example pair quotes
    runs that arrived before the cutoff, or runs of unknown arrival, is
    retired as on deletion: it is soft-deleted and its pair's quoted turns are
    emptied.
    """
    counts = {"instant_eval_runs": 0, "insight_runs": 0, "why_explanations": 0}
    if cutoff is None:
        return counts
    cutoff = source_time(cutoff)
    if cutoff is None:
        raise ValueError("A retention cutoff must be a datetime")
    rows = _expired_instant_rows(organization_id, cutoff)
    while True:
        tasks = list(
            rows.order_by("task_id")
            .values_list("task_id", flat=True)
            .distinct()[:BATCH_SIZE]
        )
        if not tasks:
            break
        for task_id in tasks:
            if not _retire_instant_task(task_id, organization_id=organization_id):
                # Legacy rows can precede their InstantEvalRun record. Their
                # task is marked deleted like any other; the rows stay.
                EvalTask._base_manager.filter(
                    pk=task_id, project__organization_id=organization_id
                ).update(deleted=True, deleted_at=timezone.now())
            counts["instant_eval_runs"] += 1

    counts["insight_runs"] = _expire_insights(organization_id, cutoff)
    if not _plan_windows_enforced():
        return counts
    counts["why_explanations"] = _expire_why_explanations(organization_id, cutoff)
    facts_expired = _expire_topic_facts(organization_id, cutoff)
    logger.info(
        "analysis_retention_topics_expired",
        organization_id=str(organization_id),
        rows=facts_expired,
    )
    return counts


def _insights_to_date(
    organization_id, cutoff: datetime
) -> Iterator[tuple[UUID, datetime | None]]:
    """The organization's runs whose stored date is before ``cutoff`` or missing,
    each with the date of the text it read itself. A run whose own date is
    unknown has its stored one, and None without either."""
    runs = (
        InsightRun._base_manager.using("default")
        .filter(organization_id=organization_id)
        .annotate(
            has_text=Exists(
                InsightUnit.objects.filter(run_id=OuterRef("pk")).exclude(**_NO_TEXT)
            )
        )
        # Units stay after a run is marked deleted, so they select only a live
        # run; a deleted run is still picked up by its payload. Empty pending
        # runs are not materialized copies yet.
        .filter(
            Q(source_created_at__lt=cutoff, deleted=False)
            | Q(source_created_at__isnull=True, has_text=True, deleted=False)
            | (
                (Q(source_created_at__lt=cutoff) | Q(source_created_at__isnull=True))
                & (
                    ~Q(result={})
                    | Q(settings__has_key="taxonomy")
                    | Q(progress__has_key="recent")
                )
            )
        )
        .order_by("pk")
    )
    cursor = None
    while True:
        page = runs if cursor is None else runs.filter(pk__gt=cursor)
        stored = dict(page.values_list("pk", "source_created_at")[:BATCH_SIZE])
        if not stored:
            return
        cursor = next(reversed(stored))
        own = _own_source_times(list(stored))
        for run_id, date in stored.items():
            yield run_id, own[run_id] or date


def _compared_with_expired(organization_id, going=()) -> list[UUID]:
    """The live runs that show a comparison with a retired run, or with one of
    ``going``, without those of ``going`` themselves."""
    runs = InsightRun._base_manager.using("default").filter(
        organization_id=organization_id
    )
    previous = {
        run_id: str(previous_id)
        for run_id, previous_id in runs.filter(
            deleted=False, result__changes__has_key="previous_run_id"
        ).values_list("pk", "result__changes__previous_run_id")
        if previous_id and run_id not in going
    }
    retired = {str(run_id) for run_id in going} | {
        str(run_id)
        for run_id in runs.filter(
            pk__in=_uuids(previous.values()), stage="expired", deleted=True
        ).values_list("pk", flat=True)
    }
    return [run_id for run_id, before in previous.items() if before in retired]


def _drop_comparison(run_id) -> None:
    with transaction.atomic():
        runs = InsightRun._base_manager.using("default").filter(id=run_id)
        run = runs.select_for_update(of=("self",)).first()
        if run is None or "changes" not in (run.result or {}):
            return
        own = {key: value for key, value in run.result.items() if key != "changes"}
        # Its summary may still name a number of the other run, so a deletion of what
        # that run had read has to find this one (``_outliving_runs``).
        compared_with = (run.result["changes"] or {}).get("previous_run_id")
        runs.update(
            result=own,
            settings={**(run.settings or {}), "compared_with": compared_with},
            updated_at=timezone.now(),
        )


def _expire_insights(organization_id, cutoff: datetime) -> int:
    """Retire the runs that read text from before ``cutoff``, or text of unknown
    age. A younger run keeps what it wrote. It loses the comparison with a run
    that went, and gets its own date where it had taken over an older one.
    Returns how many were retired."""
    retired = 0
    for run_id, date in _insights_to_date(organization_id, cutoff):
        if date is None or date < cutoff:
            retired += int(_retire_insight(run_id, organization_id))
        else:
            InsightRun._base_manager.using("default").filter(
                Q(source_created_at__isnull=True) | Q(source_created_at__lt=cutoff),
                id=run_id,
            ).update(source_created_at=date)
    # After every run of the organization, so that a night that broke off in the
    # middle is made good by the next one.
    for run_id in _compared_with_expired(organization_id):
        _drop_comparison(run_id)
    return retired


# Where a saved change explanation keeps its example pair; of each of the
# pair's two runs, its trace id and its quoted turns; and when the earliest
# span of the two runs arrived.
_WHY_PAIR = "result__behaviour__summary__example_pair"
_WHY_SIDES = ("before", "after")
_WHY_PAIR_TRACES = tuple(f"{_WHY_PAIR}__{side}__trace_id" for side in _WHY_SIDES)
_WHY_PAIR_SESSIONS = tuple(f"{_WHY_PAIR}__{side}__session_ids" for side in _WHY_SIDES)
_WHY_PAIR_LEGACY_SESSIONS = tuple(
    f"{_WHY_PAIR}__{side}__session_id" for side in _WHY_SIDES
)
_WHY_PAIR_TURNS = tuple(f"{_WHY_PAIR}__{side}__turns" for side in _WHY_SIDES)
_WHY_PAIR_ARRIVAL = f"{_WHY_PAIR}__source_created_at"


def _spellings(value) -> set[str]:
    """An id as stored, and as a UUID with and without dashes when it is
    one."""
    text = str(value)
    found = {text}
    for valid in _uuids([text]):
        found.update((valid, UUID(valid).hex))
    return found


_COPIED_LIST_KEYS = {"evidence", "turns"}
_COPIED_TEXT_KEYS = {
    "content",
    "excerpt",
    "quote",
    "snippet",
    "text",
    "transcript",
}
_COPIED_TEXT_SUFFIXES = ("_text", "_quote", "_snippet", "_transcript")


def _scrub_copied_text(value: object) -> object:
    """Remove copied conversation text anywhere in a retired payload. A field
    that holds such text is emptied whole, whether it is a string, a list or
    an object."""
    if isinstance(value, dict):
        scrubbed: dict[object, object] = {}
        for key, item in value.items():
            name = str(key).lower()
            if name in _COPIED_LIST_KEYS:
                scrubbed[key] = []
            elif name in _COPIED_TEXT_KEYS or name.endswith(_COPIED_TEXT_SUFFIXES):
                if isinstance(item, str):
                    scrubbed[key] = ""
                elif isinstance(item, list):
                    scrubbed[key] = []
                elif isinstance(item, dict):
                    scrubbed[key] = {}
                else:
                    scrubbed[key] = item
            else:
                scrubbed[key] = _scrub_copied_text(item)
        return scrubbed
    if isinstance(value, list):
        return [_scrub_copied_text(item) for item in value]
    return value


def _without_turns(result: object) -> dict:
    """A saved explanation's result with all copied conversation text removed."""
    scrubbed = _scrub_copied_text(result)
    return scrubbed if isinstance(scrubbed, dict) else {}


def _retire_why_rows(ids) -> int:
    """Soft-delete these change explanations and empty their example pairs'
    quoted turns, as a retired report's own copied payload is cleared; a
    row already deleted keeps its deletion time. The model's managers
    refuse any write to a completed explanation's result, so this writes
    through the plain base manager, under each row's lock. Returns how many
    rows were written."""
    from tracer.models.why import WhyExplanation

    rows = WhyExplanation._base_manager.using("default")
    written = 0
    for start in range(0, len(ids), BATCH_SIZE):
        with transaction.atomic(using="default"):
            batch = list(
                rows.select_for_update()
                .filter(id__in=ids[start : start + BATCH_SIZE])
                .order_by("pk")
                .values_list("id", "deleted_at", "result")
            )
            now = timezone.now()
            for explanation_id, deleted_at, result in batch:
                written += rows.filter(id=explanation_id).update(
                    deleted=True,
                    deleted_at=deleted_at or now,
                    updated_at=now,
                    result=_without_turns(result),
                )
    return written


def _retire_why_explanations(
    project_id,
    trace_ids,
    *,
    session_ids=(),
    every_pair: bool,
    session_resolution_failed: bool = False,
) -> int:
    """Retire saved pairs matching deleted traces or recorded sessions.

    Legacy pairs without session ids are retired wholesale only when the
    session was confirmed deleted or its identity lookup failed.
    """
    from tracer.models.why import WhyExplanation

    gone = set(trace_ids)
    rows = WhyExplanation.no_workspace_objects.filter(project_id=project_id)
    pairs = rows.values_list(
        "id", *_WHY_PAIR_TRACES, *_WHY_PAIR_SESSIONS, *_WHY_PAIR_LEGACY_SESSIONS
    )
    gone_sessions = set(session_ids)
    quoting = []
    for explanation_id, *values in pairs.iterator(chunk_size=BATCH_SIZE):
        quoted = values[: len(_WHY_PAIR_TRACES)]
        pair_sessions = values[len(_WHY_PAIR_TRACES) :]
        new_sessions = pair_sessions[: len(_WHY_PAIR_SESSIONS)]
        old_sessions = pair_sessions[len(_WHY_PAIR_SESSIONS) :]
        found = [value for value in quoted if value]
        recorded_sessions = []
        for side_values in zip(new_sessions, old_sessions, strict=True):
            value = side_values[0] or side_values[1]
            if isinstance(value, list):
                recorded_sessions.append([item for item in value if item])
            else:
                recorded_sessions.append([value] if value else [])
        if not found and not any(recorded_sessions):
            continue
        trace_match = any(_spellings(value) & gone for value in found)
        session_match = any(
            _spellings(value) & gone_sessions
            for side_values in recorded_sessions
            for value in side_values
        )
        missing_side_session = any(not side_values for side_values in recorded_sessions)
        legacy_fallback = missing_side_session and (
            every_pair or session_resolution_failed
        )
        if (
            trace_match
            or session_match
            or legacy_fallback
            or (session_resolution_failed and (found or any(recorded_sessions)))
        ):
            quoting.append(explanation_id)
    return _retire_why_rows(quoting)


def _expired_why_explanations(
    organization_id, cutoff: datetime
) -> Iterator[list[tuple[UUID, datetime | None]]]:
    """In pages, the organization's change explanations whose example pair
    quotes runs that arrived before ``cutoff``, or runs whose arrival the pair
    does not record, each with that arrival. A live explanation is taken while
    it holds a pair; a deleted one only while its pair still holds quoted
    turns, so an emptied one is not written again."""
    from tracer.models.why import WhyExplanation

    rows = WhyExplanation._base_manager.using("default").filter(
        organization_id=organization_id, **{f"{_WHY_PAIR}__isnull": False}
    )
    columns = ("pk", "deleted", _WHY_PAIR_ARRIVAL, *_WHY_PAIR_TRACES, *_WHY_PAIR_TURNS)
    cursor = None
    while True:
        page = rows if cursor is None else rows.filter(pk__gt=cursor)
        found = list(page.order_by("pk").values_list(*columns)[:BATCH_SIZE])
        if not found:
            return
        cursor = found[-1][0]
        expired = []
        for explanation_id, deleted, arrived, before, after, *turns in found:
            if not (before or after):
                continue
            stamp = source_time(arrived)
            if stamp is not None and stamp >= cutoff:
                continue
            if not deleted or any(turns):
                expired.append((explanation_id, stamp))
        yield expired


def _expire_why_explanations(organization_id, cutoff: datetime) -> int:
    """Retire (``_retire_why_rows``) the ``_expired_why_explanations``, as
    Instant eval rows and Insights reports of unknown arrival are retired.
    Returns how many were retired."""
    return sum(
        _retire_why_rows([explanation_id for explanation_id, _ in page])
        for page in _expired_why_explanations(organization_id, cutoff)
    )


@primary_required
def fence_analysis_sources(project: Project, *, cutoff: datetime | None = None) -> int:
    """Advance the project's source epoch and retire its in-flight Instant runs.

    Source deletion calls this once per project before its copy sweeps. A run
    still reading source data has no copy to match yet, so every pending or
    running Instant run of the project is retired here, but for one made after
    ``cutoff`` (as in ``retire_analysis_sources``), which never read what was
    deleted.
    """
    from tracer.models.project import Project

    # Writers lock project before run and compare the epoch captured before
    # reading. This also fences the first write, when no copied rows exist.
    # Under an outer transaction this lock deliberately remains held until its
    # commit; no Insights path takes a project lock after config/run locks.
    Project._base_manager.using("default").filter(pk=project.pk).update(
        analysis_source_generation=F("analysis_source_generation") + 1
    )
    active = InstantEvalRun.objects.filter(
        project_id=project.pk,
        cancelled_at__isnull=True,
        eval_task__status__in=[EvalTaskStatus.PENDING, EvalTaskStatus.RUNNING],
    )
    if cutoff is not None:
        active = active.filter(eval_task__created_at__lte=cutoff)
    instant_count = 0
    while True:
        task_ids = list(
            active.order_by("pk").values_list("eval_task_id", flat=True)[:BATCH_SIZE]
        )
        if not task_ids:
            break
        for task_id in task_ids:
            instant_count += _retire_instant_task(
                task_id, organization_id=project.organization_id
            )
    return instant_count


def _outliving_runs(project_id, copied_units) -> list[UUID]:
    """The project's live runs that hold something written from a run that is gone
    itself, when that run had read one of ``copied_units``.

    Retention takes a run by its own age and leaves the younger ones, which were
    sorted into its categories or compared with it. The units of the gone run stay,
    so they still say what it had read."""
    readers = copied_units.filter(run__deleted=True).values_list("run_id", flat=True)
    gone = [str(run_id) for run_id in readers.distinct()]
    if not gone:
        return []
    return list(
        InsightRun._base_manager.using("default")
        .filter(project_id=project_id, deleted=False)
        .filter(
            Q(settings__taxonomy__source_run_id__in=gone)
            | Q(settings__compared_with__in=gone)
            | Q(result__changes__previous_run_id__in=gone)
        )
        .values_list("pk", flat=True)
    )


@primary_required
def retire_analysis_sources(
    *,
    project_id,
    trace_ids=(),
    session_ids=(),
    cutoff: datetime | None = None,
    unchecked=(),
) -> dict[str, int]:
    """Forget copies after an explicitly deleted trace/session, including CH-only sessions.

    ``session_ids`` are sessions deleted whole, under every id they are stored
    by (``merged_ids``). The sessions of traces deleted out of them are not:
    those go to ``retire_session_copies``. Nothing here reads ClickHouse, so
    a caller may hold the project.

    New Insights units carry source identities. Legacy user units cannot prove
    which source contributed, so deleting source data in that project retires
    those unproven user reports rather than retaining possible quotations.
    Every Ask row names the trace or session it read. Whether one read by
    trace belongs to a deleted session is not recorded on the oldest rows, so
    a deleted session retires those too; a deleted trace never does.

    A saved change explanation's example pair records its two traces and all
    session ids seen on each side:
    - a trace deleted while its session stays retires only the explanations
      whose pair quotes that trace;
    - a session deleted (in Postgres, or as a ClickHouse-only session) retires
      pairs that record one of its merged ids. Legacy pairs with a missing side
      session id are retired conservatively when the session is deleted or its
      identity lookup is unchecked.
    A retired explanation is soft-deleted and its pair's quoted turns are
    emptied; the pair's trace ids and labels and the explanation's status
    stay.

    ``cutoff`` is for a caller that may run long after the delete: when the
    source was already gone for every new read. An Ask run or report made
    after it read what is left, and is kept. Topics' reading goes whenever it
    was stored: until the fence here commits, one begun before the delete can
    still be stored after it.
    """
    from tracer.models.project import Project

    project = Project._base_manager.only("organization_id").get(id=project_id)
    # Source text may carry OTel hex ids while PG/API ids are hyphenated UUIDs.
    trace_ids = _all_spellings(trace_ids)
    session_ids = _all_spellings(session_ids)
    if not trace_ids and not session_ids:
        return {"instant_eval_runs": 0, "insight_runs": 0, "why_explanations": 0}
    instant_count = fence_analysis_sources(project, cutoff=cutoff)
    retired = _retire_copies(
        project, trace_ids, session_ids, whole=True, unrecorded=True, cutoff=cutoff
    )
    # A pair records both trace and session ids in new rows. A trace deleted
    # alone leaves its session live, so only pairs quoting the trace go. A
    # deleted session matches only pairs that record that session. Legacy pairs
    # without session ids fall back to every pair when the session is confirmed
    # deleted or its identity cannot be resolved.
    every_pair = False
    session_resolution_failed = bool(unchecked)
    gone_sessions: set[str] = set()
    if session_ids:
        _, marked_sessions = deleted_source_ids(
            project_id, session_ids=session_ids, sessions_resolved=True
        )
        # Once one requested/merged session is confirmed deleted, every merged
        # spelling is unsafe to retain. ``unchecked`` means the remap lookup
        # could not prove the remaining identities, so legacy pairs also fall
        # back to retirement.
        gone_sessions = set(session_ids) if marked_sessions else set()
        every_pair = bool(gone_sessions or unchecked)
    explanations = _retire_why_explanations(
        project_id,
        trace_ids,
        session_ids=gone_sessions,
        every_pair=every_pair,
        session_resolution_failed=session_resolution_failed,
    )
    return {
        "instant_eval_runs": instant_count + retired["instant_eval_runs"],
        "insight_runs": retired["insight_runs"],
        "why_explanations": explanations,
    }


@primary_required
def retire_session_copies(
    *,
    project_id,
    session_ids,
    whole: bool = False,
    cutoff: datetime | None = None,
    fenced_at: datetime | None = None,
) -> dict[str, int]:
    """Forget what was read from these sessions, under every id they are
    stored by (``merged_ids``, read before the caller's transaction).

    For sessions some of whose traces were deleted: a session's or a user's
    copy can quote any of its traces, so the Ask runs, reports and Topics
    readings made of the session or its user go, even while other traces keep
    the session live. What was read of one trace goes with that trace
    (``retire_analysis_sources``), so what was read of the live ones stays.
    ``whole`` is for a session deleted whole, whose traces' copies go too.
    ``cutoff`` is as in ``retire_analysis_sources``.

    The delete of the source has fenced the project's reads already; this
    takes the project first, as every removal does. ``fenced_at`` is a time
    after that fence committed, for a caller that may run long after it: no
    reading begun before the fence is stored any more, so Topics' reading made
    since is of what is left, and is kept.
    """
    from tracer.models.project import Project

    session_ids = _all_spellings(session_ids)
    if not session_ids:
        return {"instant_eval_runs": 0, "insight_runs": 0}
    with transaction.atomic(using="default"):
        project = (
            Project._base_manager.using("default")
            .select_for_update(no_key=True)
            .only("organization_id")
            .get(id=project_id)
        )
        return _retire_copies(
            project,
            [],
            session_ids,
            whole=whole,
            unrecorded=False,
            cutoff=cutoff,
            fenced_at=fenced_at,
        )


def _all_spellings(values) -> list[str]:
    """Each id as given and, for a UUID, with and without dashes."""
    given = [str(value) for value in values]
    return list(
        dict.fromkeys(
            [
                *given,
                *(
                    spelling
                    for value in _uuids(given)
                    for spelling in (value, UUID(value).hex)
                ),
            ]
        )
    )


def _retire_copies(
    project: Project,
    trace_ids: list[str],
    session_ids: list[str],
    *,
    whole: bool,
    unrecorded: bool,
    cutoff: datetime | None,
    fenced_at: datetime | None = None,
) -> dict[str, int]:
    """Retires the project's Ask runs, reports and Topics readings made of
    these traces and sessions. Unless the sessions were deleted ``whole``, a
    copy read by trace is matched by its trace only, never by its session.
    ``unrecorded`` also takes the copies too old to record what they read:
    reports by user, and with a session deleted, Ask rows with no sessions."""
    project_id = project.pk
    of_sessions = Q(source_session_deleted=True)
    if not whole:
        of_sessions &= ~Q(unit__in=("traces", "spans"))
    copied_sources = (
        Q(unit="traces", row_id__in=trace_ids)
        | Q(trace_id__in=trace_ids)
        | Q(unit="sessions", row_id__in=session_ids)
    )
    if session_ids:
        copied_sources |= of_sessions
        if unrecorded:
            # Existing legacy rows have no owning-session proof; do not preserve
            # their excerpts merely because the source was ingested only into CH.
            copied_sources |= Q(source_session_ids__isnull=True)
    instant_count = 0
    rows = (
        InstantEvalRow.objects.filter(task__project_id=project_id, task__deleted=False)
        .alias(
            source_session_deleted=RawSQL(
                "source_session_ids ?| %s", [session_ids], output_field=BooleanField()
            ),
        )
        .filter(copied_sources)
    )
    if cutoff is not None:
        rows = rows.filter(task__created_at__lte=cutoff)
    while True:
        task_ids = list(
            rows.order_by("task_id")
            .values_list("task_id", flat=True)
            .distinct()[:BATCH_SIZE]
        )
        if not task_ids:
            break
        for task_id in task_ids:
            instant_count += _retire_instant_task(
                task_id, organization_id=project.organization_id
            )
    of_sessions = (
        Q(run__unit="sessions", unit_id__in=session_ids)
        | Q(session_id__in=session_ids)
        | Q(source_session_deleted=True)
    )
    if not whole:
        of_sessions &= Q(run__unit__in=("sessions", "users"))
    predicate = (
        Q(run__unit="traces", unit_id__in=trace_ids)
        | Q(source_trace_deleted=True)
        | of_sessions
    )
    if unrecorded:
        predicate |= Q(run__unit="users", metrics__source_trace_ids__isnull=True)
    copied_units = (
        InsightUnit.objects.filter(run__project_id=project_id)
        .alias(
            source_trace_deleted=RawSQL(
                "(metrics -> 'source_trace_ids') ?| %s",
                [trace_ids],
                output_field=BooleanField(),
            ),
            source_session_deleted=RawSQL(
                "(metrics -> 'source_session_ids') ?| %s",
                [session_ids],
                output_field=BooleanField(),
            ),
        )
        .filter(predicate)
    )
    if cutoff is not None:
        copied_units = copied_units.filter(run__created_at__lte=cutoff)
    units = copied_units.filter(run__deleted=False)
    if cutoff is not None:
        units = units.filter(run__created_at__lte=cutoff)
    retired = 0
    while True:
        run_ids = list(
            units.order_by("run_id")
            .values_list("run_id", flat=True)
            .distinct()[:BATCH_SIZE]
        )
        if not run_ids:
            break
        retired += retire_insight_runs(run_ids, organization_id=project.organization_id)
    # However new these are themselves: what they took over was written from the
    # deleted source, as with the followers of a live run that had read it.
    retired += retire_insight_runs(
        _outliving_runs(project_id, copied_units),
        organization_id=project.organization_id,
    )
    _retire_topic_units(
        project_id,
        [*trace_ids, *session_ids],
        session_ids if whole else [],
        fenced_at=fenced_at,
    )
    return {"instant_eval_runs": instant_count, "insight_runs": retired}


# Topics' readings of sessions and traces (facts, their topic assignments and
# map points) follow their source like every other copy here: a source delete
# tombstones them, as does retention while plan windows are enforced, and the
# quotes and root-cause evidence that cite them are dropped. The imports stay
# inside the functions: ee/agenthub/topics/discover.py imports this module.
def _topic_store():
    """Topics' store, or None in a build without it."""
    try:
        from tracer.services.topics import store
    except ImportError:
        return None
    return store


def _topic_erasure():
    try:
        from tracer.services.topics import erasure
    except ImportError:
        return None
    return erasure


def _trace_facts_of_sessions(project_id, session_ids) -> set[str]:
    """Trace-unit facts (voice calls) whose session was deleted: a delete
    that names only sessions still reaches them through attrs.session_id."""
    if not session_ids:
        return set()
    try:
        from tracer.models.topics import TopicSessionFact
    except ImportError:
        return set()
    found: set[str] = set()
    session_ids = list(session_ids)
    for start in range(0, len(session_ids), BATCH_SIZE):
        found.update(
            str(value)
            for value in TopicSessionFact._base_manager.using("default")
            .filter(
                project_id=project_id,
                unit="traces",
                deleted=False,
                attrs__session_id__in=session_ids[start : start + BATCH_SIZE],
            )
            .values_list("unit_id", flat=True)
        )
    return found


def _retire_topic_units(
    project_id, unit_ids, session_ids, *, fenced_at: datetime | None = None
) -> int:
    """Tombstones the Topics rows of deleted traces and sessions and drops
    the quotes citing them. Raises on failure, so the caller's delete rolls
    back rather than leave summaries of a deleted source behind.

    A unit read since ``fenced_at`` (as in ``retire_session_copies``, which
    holds the project) keeps its rows. The quotes citing it go all the same:
    they do not say which of its readings they came from."""
    store = _topic_store()
    if store is None:
        return 0
    ids = {str(value) for value in unit_ids if value}
    ids |= _trace_facts_of_sessions(project_id, session_ids)
    ordered = sorted(ids)
    erasure = _topic_erasure()
    retired = 0
    for start in range(0, len(ordered), BATCH_SIZE):
        batch = ordered[start : start + BATCH_SIZE]
        gone = batch
        if fenced_at is not None:
            kept = store.read_since(project_id, batch, fenced_at)
            gone = [uid for uid in batch if store.canonical_unit_id(uid) not in kept]
        retired += store.tombstone_units(str(project_id), gone)
        if erasure is not None:
            erasure.scrub_quotes(project_id, batch)
    return retired


def _expired_topic_facts(organization_id, cutoff: datetime) -> Iterator[tuple]:
    """For each project of the organization that has Topics, its live facts
    read from a unit that started before ``cutoff``."""
    store = _topic_store()
    if store is None:
        return
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig

    project_ids = (
        TopicConfig._base_manager.using("default")
        .filter(project__organization_id=organization_id)
        .values_list("project_id", flat=True)
    )
    since = datetime(1970, 1, 1, tzinfo=UTC)
    for project in (
        Project._base_manager.using("default")
        .filter(id__in=project_ids)
        .iterator(chunk_size=BATCH_SIZE)
    ):
        yield project.id, store.facts(project, window=(since, cutoff))


def _expire_topic_facts(organization_id, cutoff: datetime) -> int:
    """Tombstones the ``_expired_topic_facts``, oldest first, and drops the
    quotes citing them."""
    store = _topic_store()
    erasure = _topic_erasure()
    expired = 0
    for project_id, facts in _expired_topic_facts(organization_id, cutoff):
        while True:
            ids = [
                str(value)
                for value in facts.order_by("started_at", "id").values_list(
                    "unit_id", flat=True
                )[:BATCH_SIZE]
            ]
            if not ids:
                break
            changed = store.tombstone_units(str(project_id), ids)
            if erasure is not None:
                erasure.scrub_quotes(project_id, ids)
            expired += changed
            if not changed:
                # Nothing left to tombstone: never loop on rows the store
                # keeps returning.
                break
    return expired
