"""Which evaluations and scores belong to a project that is being deleted.

Neither has to say so. An evaluation names a config or a task, and one imported
with its trace names neither. A score names its project only since there is a
column for it. What they name besides that, a trace, a span or a session, is an
id without a constraint, and a sender may pick the same id in two projects. So
ownership is worked out here, for the delete request and for the background
work alike, and a row that two projects could own is given to neither.

The querysets hold live rows stored by ``cutoff``, the time of the deletion.
Deleted traces, spans, configs and tasks still tell whose a row is.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from django.db.models import Case, CharField, Exists, F, OuterRef, Q, QuerySet, When
from django.db.models.functions import Cast

from tracer.models.eval_task import EvalTask
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession

if TYPE_CHECKING:
    from model_hub.models.score import Score

MINE, CONTESTED, OTHER = "mine", "contested", "other"


# ---------------------------------------------------------------------------
# Evaluations
# ---------------------------------------------------------------------------


def _stored_evaluations(cutoff: datetime) -> QuerySet[EvalLogger]:
    return EvalLogger.no_workspace_objects.filter(created_at__lte=cutoff)


def evaluations_by_config(
    project_ids: Collection[Any], cutoff: datetime
) -> QuerySet[EvalLogger]:
    return _stored_evaluations(cutoff).filter(
        custom_eval_config__project_id__in=project_ids
    )


def evaluations_by_task(
    project_ids: Collection[Any], cutoff: datetime
) -> QuerySet[EvalLogger]:
    """Results that name a task and no config. The task ids stay in the
    database: a project may have any number of them."""
    tasks = (
        EvalTask._base_manager.filter(project_id__in=project_ids)
        .order_by()
        .annotate(task_key=Cast("pk", CharField()))
        .values("task_key")
    )
    return _stored_evaluations(cutoff).filter(
        custom_eval_config__isnull=True, eval_task_id__in=tasks
    )


def _unattributed_evaluations(cutoff: datetime) -> QuerySet[EvalLogger]:
    return _stored_evaluations(cutoff).filter(
        Q(eval_task_id__isnull=True) | Q(eval_task_id=""),
        custom_eval_config__isnull=True,
    )


def evaluations_on_traces(
    project_ids: Collection[Any], trace_ids: Collection[Any], cutoff: datetime
) -> QuerySet[EvalLogger]:
    """Results that name neither a config nor a task, as an import stores them,
    on these traces. The trace and the span have to be of one project."""
    return _unattributed_evaluations(cutoff).filter(
        trace_id__in=trace_ids,
        trace__project_id__in=project_ids,
        observation_span__project_id=F("trace__project_id"),
    )


def contested_evaluations_on_traces(
    project_id: Any, trace_ids: Collection[Any], cutoff: datetime
) -> QuerySet[EvalLogger]:
    """Those whose span is another project's, or is not stored."""
    return (
        _unattributed_evaluations(cutoff)
        .filter(trace_id__in=trace_ids, trace__project_id=project_id)
        .exclude(observation_span__project_id=project_id)
    )


def evaluations_on_sessions(
    project_ids: Collection[Any], session_ids: Collection[Any], cutoff: datetime
) -> QuerySet[EvalLogger]:
    """As ``evaluations_on_traces``, for results of whole sessions."""
    return _unattributed_evaluations(cutoff).filter(
        trace_id__isnull=True,
        observation_span_id__isnull=True,
        trace_session_id__in=session_ids,
        trace_session__project_id__in=project_ids,
    )


# ---------------------------------------------------------------------------
# Scores. ``Score.project`` is a project of the model hub; the tracer's is
# ``tracer_project_id``.
# ---------------------------------------------------------------------------


def _stored_scores(organization_id: Any, cutoff: datetime) -> QuerySet[Score]:
    from model_hub.models.score import Score

    return Score.no_workspace_objects.filter(
        organization_id=organization_id, created_at__lte=cutoff
    )


def stamped_scores(
    project_ids: Collection[Any], organization_id: Any, cutoff: datetime
) -> QuerySet[Score]:
    """Scores that name one of these projects of the organization."""
    return _stored_scores(organization_id, cutoff).filter(
        tracer_project_id__in=project_ids
    )


def unstamped_scores(
    organization_id: Any, workspace_id: Any, cutoff: datetime
) -> QuerySet[Score]:
    """The organization's scores on a trace, span or session that do not say
    whose it is, in the workspace or in none. ``score_verdicts`` tells."""
    rows = _stored_scores(organization_id, cutoff).filter(
        Q(trace_id__isnull=False)
        | Q(observation_span_id__isnull=False)
        | Q(trace_session_id__isnull=False),
        tracer_project_id__isnull=True,
    )
    if workspace_id is not None:
        rows = rows.filter(Q(workspace_id__isnull=True) | Q(workspace_id=workspace_id))
    return rows


class ScoreSource(NamedTuple):
    """Everything about an unstamped score that tells whose it is, ids as text."""

    score_id: str
    workspace_id: str | None
    trace_id: str | None
    span_id: str | None
    session_id: str | None
    label_id: str
    # A label of one project scores only what that project stores.
    label_project_id: str | None
    # The item retains its project when the collector source ages out.
    queue_project_id: str | None
    matching_item_id: str | None

    def named(self) -> list[tuple[str, str]]:
        return [
            (kind, value)
            for kind, value in (
                ("trace", self.trace_id),
                ("span", self.span_id),
                ("session", self.session_id),
            )
            if value
        ]


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def score_sources(rows: QuerySet[Score]) -> list[ScoreSource]:
    # A soft project id on an unrelated or foreign item is a conflict, never
    # authority to delete. Save the matching item with the other evidence so
    # the locked reread catches a changed attachment as well.
    same_source = (
        Q(
            source_type="observation_span",
            queue_item__observation_span_id=F("observation_span_id"),
        )
        | Q(source_type="trace", queue_item__trace_id=F("trace_id"))
        | Q(
            source_type="trace_session",
            queue_item__trace_session_id=F("trace_session_id"),
        )
    )
    same_scope = (
        Q(
            queue_item__source_type=F("source_type"),
            queue_item__organization_id=F("organization_id"),
            queue_item__queue__organization_id=F("organization_id"),
            label__organization_id=F("organization_id"),
        )
        & (
            Q(queue_item__queue__project_id__isnull=True)
            | Q(queue_item__queue__project_id=F("queue_item__project_id"))
        )
        & (
            Q(queue_item__workspace_id__isnull=True)
            | Q(queue_item__workspace_id=F("queue_item__project__workspace_id"))
            | Q(
                queue_item__project__workspace_id__isnull=True,
                queue_item__workspace__is_default=True,
            )
        )
    )
    return [
        ScoreSource._make(map(_text, row))
        for row in rows.values_list(
            "pk",
            "workspace_id",
            "trace_id",
            "observation_span_id",
            "trace_session_id",
            "label_id",
            "label__project_id",
            "queue_item__project_id",
            Case(When(same_source & same_scope, then=F("queue_item_id"))),
        )
    ]


class SourceOwners:
    """The projects of one organization that hold each trace, span and session
    some scores name. Deleted rows, and deleted projects, count.

    Postgres is asked here. ``stored`` is what ClickHouse answered: rows of
    ``(kind, source id, project id, disputed)``.
    """

    def __init__(
        self,
        organization_id: Any,
        sources: Collection[ScoreSource],
        stored: Iterable[Sequence[Any]],
    ) -> None:
        self._owners: dict[tuple[str, str], set[str]] = defaultdict(set)
        self._disputed: set[tuple[str, str, str]] = set()
        for kind, source_id, project_id, disputed in stored:
            self._owners[kind, source_id].add(project_id)
            if disputed:
                self._disputed.add((kind, source_id, project_id))
        for kind, model in (
            ("trace", Trace),
            ("span", ObservationSpan),
            ("session", TraceSession),
        ):
            ids = ids_of_kind(sources, kind)
            if not ids:
                continue
            rows = model._base_manager.filter(pk__in=ids)
            for source_id, project_id in rows.values_list("pk", "project_id"):
                self._owners[kind, str(source_id)].add(str(project_id))
        # Only the projects that were found, not all the organization has.
        found = {owner for owners in self._owners.values() for owner in owners}
        self._workspaces: dict[str, str | None] = {
            str(project_id): _text(workspace_id)
            for project_id, workspace_id in Project._base_manager.filter(
                organization_id=organization_id, pk__in=found
            ).values_list("pk", "workspace_id")
        }

    def of(self, kind: str, source_id: str, workspace_id: str | None) -> set[str]:
        """The organization's projects with this id, without those of another
        workspace than the score's."""
        return {
            project_id
            for project_id in self._owners.get((kind, source_id), ())
            if project_id in self._workspaces
            and (
                workspace_id is None
                or self._workspaces[project_id] in (None, workspace_id)
            )
        }

    def disputed(self, kind: str, source_id: str, project_id: str) -> bool:
        """Whether a row of the project with this id names another organization."""
        return (kind, source_id, project_id) in self._disputed


def other_projects(
    organization_id: Any,
    project_id: Any,
    workspace_ids: Collection[str | None],
    *,
    after: str | None,
    limit: int,
) -> list[str]:
    """The next ``limit`` of the organization's other projects that could own a
    score of these workspaces, in id order from behind ``after``."""
    rows = Project._base_manager.filter(organization_id=organization_id).exclude(
        pk=project_id
    )
    if None not in workspace_ids:
        rows = rows.filter(
            Q(workspace_id__isnull=True) | Q(workspace_id__in=workspace_ids)
        )
    if after is not None:
        rows = rows.filter(pk__gt=after)
    return [str(pk) for pk in rows.order_by("pk").values_list("pk", flat=True)[:limit]]


def ids_of_kind(sources: Collection[ScoreSource], kind: str) -> list[str]:
    return sorted(
        {
            source_id
            for source in sources
            for named, source_id in source.named()
            if named == kind
        }
    )


def score_verdict(source: ScoreSource, owners: SourceOwners, project_id: Any) -> str:
    """Whether the score is the project's.

    The trace decides when the score names one: another trace may hold a span
    of the same id. ``CONTESTED`` is a score the project may own while
    something speaks against it: another project has the trace too, nothing is
    known of the trace, the label is of another project, or a row with the id
    names another organization.

    An owner that is not known yet can only take a score away from the project.
    So ``OTHER`` stands whoever else is found later.
    """
    mine = str(project_id)
    named = source.named()
    if not named:
        return OTHER
    deciding, *others = [
        owners.of(kind, source_id, source.workspace_id) for kind, source_id in named
    ]
    by_label = source.label_project_id == mine
    if source.queue_project_id == mine:
        # A matching retained item is direct evidence even without a span.
        # Any competing owner, label or organization keeps the step open.
        if (
            source.matching_item_id is None
            or source.label_project_id not in (None, mine)
            or any(ids - {mine} for ids in (deciding, *others))
            or any(owners.disputed(kind, key, mine) for kind, key in named)
        ):
            return CONTESTED
        return MINE
    if mine in deciding:
        alone = len(deciding) == 1 and source.queue_project_id is None
        agreed = all(mine in ids for ids in others if ids)
        undisputed = (source.label_project_id is None or by_label) and not any(
            owners.disputed(kind, source_id, mine) for kind, source_id in named
        )
        return MINE if alone and agreed and undisputed else CONTESTED
    # Only the label, or only the span or session, says that it is.
    unknown = not deciding
    may_be = by_label or (unknown and any(mine in ids for ids in others))
    return CONTESTED if may_be else OTHER


def still_unstamped(
    rows: QuerySet[Score], project_id: Any, organization_id: Any
) -> QuerySet[Score]:
    """``rows`` without those Postgres gives to another project of the
    organization: what ``score_verdict`` found, asked again by the statement
    that writes. As in ``SourceOwners.of``, a project of another workspace than
    the score's does not count."""

    def elsewhere(model: type[Any], column: str) -> Q:
        others = model._base_manager.filter(
            pk=OuterRef(column), project__organization_id=organization_id
        ).exclude(project_id=project_id)
        in_reach = others.filter(
            Q(project__workspace_id__isnull=True)
            | Q(project__workspace_id=OuterRef("workspace_id"))
        )
        # A score without a workspace may be of any of them.
        return Q(Exists(in_reach)) | Q(Exists(others), workspace_id__isnull=True)

    # With a saved item, even a secondary locator can contradict the pin.
    # Include foreign projects and a span's own organization in this check.
    unopposed_item = (
        (Q(trace__project_id__isnull=True) | Q(trace__project_id=project_id))
        & (
            Q(observation_span__project_id__isnull=True)
            | Q(observation_span__project_id=project_id)
        )
        & (
            Q(observation_span__org_id__isnull=True)
            | Q(observation_span__org_id=organization_id)
        )
        & (
            Q(trace_session__project_id__isnull=True)
            | Q(trace_session__project_id=project_id)
        )
    )
    return rows.filter(
        ~Q(queue_item__project_id=project_id) | unopposed_item,
        ~elsewhere(Trace, "trace_id"),
        Q(trace_id__isnull=False) | ~elsewhere(ObservationSpan, "observation_span_id"),
        Q(trace_id__isnull=False)
        | Q(observation_span_id__isnull=False)
        | ~elsewhere(TraceSession, "trace_session_id"),
    )
