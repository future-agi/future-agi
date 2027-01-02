"""Which engine judges an agent eval, and how a stored group of evals keeps it.

A task or a dataset evaluation is graded by many runs on many workers, some of
them for months. If each run followed the setting, a change of the setting would
mix two kinds of grading in one set of scores. So the first v2 run of a group
stores its profile, and every later run takes it from there.

A build without ``ee/`` has no agent judge: nothing here imports it at module level.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import structlog
from django.contrib.postgres.expressions import ArraySubquery
from django.db import DatabaseError, Error
from django.db.models import BooleanField, Func, Q, QuerySet, Value

from evaluations.constants import AGENT_EVALUATOR_TYPE_ID
from model_hub.models.agent_engine import AgentEngineGroup
from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiment_summary import (
    ExperimentSummaryBinding,
    ExperimentSummaryResult,
)
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from tfc.routers import force_primary

if TYPE_CHECKING:
    from ee.agent_runtime.contracts import EngineChoice

logger = structlog.get_logger(__name__)

Kind = AgentEngineGroup.Kind
Profile = AgentEngineGroup.Profile


class GroupUndecided(DatabaseError):
    """The database could not say how a stored group is graded.

    The run ends with an error, and can be tried again. A guess would be stored as a
    score, and could mix two kinds of grading in the group.
    """


class ForeignGroup(Exception):
    """The group belongs to another organization than the run."""


@contextmanager
def engine_group(kind: str, object_id: Any) -> Iterator[None]:
    """Every agent eval that runs in here belongs to one stored group."""
    try:
        from ee.agent_runtime.contracts import ENGINE_GROUP
    except ImportError:
        yield
        return
    token = ENGINE_GROUP.set((str(kind), str(object_id)) if object_id else None)
    # A run inside another one must not make the outer one ask again.
    outer = _first_answer.set(_first_answer.get())
    try:
        yield
    finally:
        # Worker threads are used again, so this also runs after an exception.
        ENGINE_GROUP.reset(token)
        _first_answer.reset(outer)


def v2_is_on(organization_id: Any) -> bool:
    """Whether the setting names a v2 engine for this organization's evals. No query,
    and no word yet on a stored group, which can still be on legacy grading."""
    try:
        from ee.agent_runtime.selection import resolve_engine
    except ImportError:
        return False
    return resolve_engine(organization_id, "eval").v2


def engine_for_eval(organization_id: Any) -> EngineChoice:
    """The engine of an agent eval that starts now, in the caller's context.

    One run asks several times: for its evidence, its examples and its judge, and for
    each eval inside a composite. The first answer holds for all of them, whatever
    happens to the group or the database meanwhile.

    With the setting on ``python`` this makes no query at all. Raises
    ``GroupUndecided`` when the database fails.
    """
    from ee.agent_runtime.contracts import ENGINE_GROUP
    from ee.agent_runtime.selection import resolve_engine

    choice = resolve_engine(organization_id, "eval")
    group = ENGINE_GROUP.get() if choice.v2 else None
    if group is None:
        return choice

    kind, object_id = group
    asked, asked_by, answer = _first_answer.get()
    if asked is group and asked_by == str(organization_id):
        if answer is None:
            raise GroupUndecided(f"{kind} {object_id} could not be read in this run")
        return answer
    _first_answer.set((group, str(organization_id), None))
    answer = _grading_of(kind, object_id, organization_id, choice)
    _first_answer.set((group, str(organization_id), answer))
    return answer


def _grading_of(
    kind: str, object_id: str, organization_id: Any, choice: EngineChoice
) -> EngineChoice:
    from ee.agent_runtime.contracts import EngineChoice

    try:
        row = stored_group(kind, object_id, organization_id, choice.profile)
    except Error as exc:
        logger.warning(
            "agent_engine_group_undecided",
            kind=kind,
            object_id=object_id,
            error_type=type(exc).__name__,
        )
        raise GroupUndecided(f"{kind} {object_id} could not be read") from exc
    except ForeignGroup:
        logger.warning(
            "agent_engine_group_of_another_organization",
            kind=kind,
            object_id=object_id,
            organization_id=str(organization_id),
        )
        return choice

    if row.profile == Profile.LEGACY:
        return EngineChoice(name="python", reason="group")
    return replace(
        choice,
        # A missing engine stays visible in the record of the run.
        reason=choice.reason if choice.reason == "engine_not_installed" else "group",
        # Only omega can take the second look. A result must not claim one that
        # the engine of this run never takes.
        second_look=row.profile == Profile.V2_LOOK and choice.name == "omega",
    )


def v2_judge_profile(organization_id: Any) -> str | None:
    """How a v2 engine grades an agent eval that starts now, or None on legacy grading.
    Asked by code that also runs in builds without the agent judge."""
    try:
        import ee.agent_runtime.selection  # noqa: F401
    except ImportError:
        return None
    choice = engine_for_eval(organization_id)
    return choice.profile if choice.v2 else None


def agent_judge_is_v2(organization_id: Any) -> bool:
    return v2_judge_profile(organization_id) is not None


def settle_group_inside(organization_id: Any, evals: Iterable[Any]) -> str | None:
    """Asked before a composite or a decision tree asks the first of its ``evals``
    (their settings). Returns the grading of a v2 engine, for the record of the result.

    Later it would be one failed eval among others, which a result without a score only
    leaves out, and which fails a scored one after the others were paid for. So a group
    that cannot be read fails the row here. Without an agent judge inside there is no
    group to read. Nothing is looked at with the setting on ``python``.
    """
    if organization_id is None or not v2_is_on(organization_id):
        return None
    return v2_judge_profile(organization_id) if _holds_agent(evals) else None


def settings_of_children(links: Iterable[CompositeEvalChild]) -> Iterator[Any]:
    """What the children of a composite or a jury may run with: the evals as they are
    today, and the versions they are pinned to."""
    for link in links:
        yield {**(link.child.config or {}), "template_id": link.child_id}
        if link.pinned_version is not None:
            yield link.pinned_version.config_snapshot


def _holds_agent(evals: Iterable[Any]) -> bool:
    """Whether one of these evals is an agent judge or a decision tree that asks one."""
    ids = set()
    for settings in evals:
        settings = settings if isinstance(settings, dict) else {}
        if settings.get("eval_type_id") == AGENT_EVALUATOR_TYPE_ID:
            return True
        nodes = (settings.get("dag") or {}).get("nodes") or []
        ids |= {
            one["template_id"] for one in (settings, *nodes) if "template_id" in one
        }
    # An eval can also run as its saved version, which can be of another type.
    templates = EvalTemplate._base_manager.filter(id__in=ids).only("id", "config")
    versions = EvalTemplateVersion.objects.get_defaults(templates).values()
    saved = [one.config for one in templates] + [
        one.config_snapshot for one in versions
    ]
    return any(
        isinstance(settings, dict)
        and settings.get("eval_type_id") == AGENT_EVALUATOR_TYPE_ID
        for settings in saved
    )


# The group and the organization that asked last, and what they were told: None when the
# group could not be read. Every run sets its own group tuple, so "is" tells the runs of
# one group apart.
_first_answer: ContextVar[tuple[Any, str | None, EngineChoice | None]] = ContextVar(
    "agent_engine_first_answer", default=(None, None, None)
)


def stored_group(
    kind: str, object_id: Any, organization_id: Any, profile: str
) -> AgentEngineGroup:
    """The row of a group. A new one gets ``profile``, or the grading that its results
    already have."""

    def first_profile() -> str:
        # A replica may not have the verdicts of the last seconds yet.
        with force_primary():
            owner = group_organization(kind, object_id)
            graded = _has_verdicts(kind, object_id, organization_id)
            copied = None
            if graded and kind == Kind.EVAL_COLUMN:
                copied = _profile_of_copies(object_id, organization_id)
        # No owner: a task that was deleted while its last rows still run.
        if owner is not None and str(owner) != str(organization_id):
            raise ForeignGroup
        return (copied or Profile.LEGACY) if graded else profile

    # Workers that start together all get here. The unique key lets one insert
    # through, and get_or_create reads that row for the others. It reads from the
    # primary database and runs first_profile only when there is no row.
    row, _created = AgentEngineGroup.objects.get_or_create(
        kind=kind,
        object_id=object_id,
        defaults={"organization_id": organization_id, "profile": first_profile},
    )
    if str(row.organization_id) != str(organization_id):
        raise ForeignGroup
    return row


def group_organization(kind: str, object_id: Any) -> Any:
    """The organization that owns a task or a dataset evaluation, or None."""
    owned: list[Any]
    if kind == Kind.EVAL_TASK:
        from tracer.models.eval_task import EvalTask

        owned = [EvalTask.no_workspace_objects.values_list("project__organization_id")]
    else:
        owned = [
            UserEvalMetric.no_workspace_objects.values_list("organization_id"),
            # The evaluator of whole runs, which has an id of its own.
            ExperimentSummaryBinding.objects.values_list(
                "experiment__dataset__organization_id"
            ),
        ]
    found = (rows.filter(id=object_id).first() for rows in owned)
    return next((row[0] for row in found if row), None)


def _has_verdicts(kind: str, object_id: Any, organization_id: Any) -> bool:
    if kind == Kind.EVAL_TASK:
        return _task_has_agent_verdicts(object_id)
    return _evaluation_has_verdicts(object_id, organization_id)


def _task_has_agent_verdicts(task_id: Any) -> bool:
    """A task can hold evals of every kind; only agent judges have a profile."""
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.observation_span import (
        EvalEntryStatus,
        EvalLogger,
        EvalRecalculation,
    )

    # Recalculate takes the old result away before the new run asks here, and brings it
    # back when that run fails.
    replaced = EvalRecalculation.objects.filter(eval_task_id=str(task_id))
    verdicts = EvalLogger._base_manager.filter(
        Q(deleted=False) | Q(id__in=replaced.values("previous_id")),
        eval_task_id=str(task_id),
        status=EvalEntryStatus.COMPLETED,
        error=False,
    )
    if verdicts.filter(eval_type_id=AGENT_EVALUATOR_TYPE_ID).exists():
        return True
    # The result of a composite or a decision tree does not name the evals in it.
    parents = CustomEvalConfig.no_workspace_objects.filter(
        Q(eval_template__template_type="composite") | Q(eval_template__eval_type="dag"),
        eval_tasks=task_id,
    ).select_related("eval_template")
    configs = [config.id for config in parents if _asks_an_agent(config.eval_template)]
    return bool(configs) and verdicts.filter(custom_eval_config__in=configs).exists()


def _asks_an_agent(template: EvalTemplate) -> bool:
    """Whether one of the evals inside a composite or a decision tree is an agent."""
    if template.template_type != "composite":
        return _holds_agent([template.config])
    links = CompositeEvalChild.no_workspace_objects.filter(parent=template)
    return _holds_agent(
        settings_of_children(links.select_related("child", "pinned_version"))
    )


# What a judge said about a recorded row. A result that is no number counts too: the
# judge has run. Every other reason stands for an evaluation that was stopped or never
# started, and that must not decide how the rest of a new evaluation is graded.
_JUDGED = (
    '$[*] ? (@.metric_id == "%s" && (@.status == "assessed" ||'
    ' (@.status == "not_assessed" && (!exists(@.reason) ||'
    ' @.reason == "non_numeric_evaluator_output"))))'
)


_RECORDS_PER_QUERY = 1000
_V2_PROFILES = (Profile.V2, Profile.V2_LOOK)


class _JsonPathExists(Func):
    """``jsonb_path_exists(column, path)``, for which Django has no lookup."""

    function = "jsonb_path_exists"
    template = "%(function)s(%(expressions)s::jsonpath)"
    output_field = BooleanField()


class _IsOneOf(Func):
    """``column = ANY(ARRAY(subquery))``: Postgres runs the subquery first and reads
    the rows through the index of the column. For ``IN (subquery)`` it may read the
    whole table instead, which holds the results of every customer."""

    template = "%(expressions)s)"
    arg_joiner = " = ANY("
    output_field = BooleanField()


def settle_before_reset(cells):
    """Remember the grading of existing scores before a reset hides them.

    Restrict discovery to affected score columns and their owning organization.
    Empty columns still choose their profile when the first judge runs.
    """
    from uuid import UUID

    from django.conf import settings

    if str(
        getattr(settings, "AGENT_ENGINE_EVAL", "python")
    ).strip().lower() == "python" and not getattr(settings, "AGENT_ENGINE_ORGS", ""):
        return
    with force_primary():
        affected = (
            cells.filter(
                column__source__in=(
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.OPTIMISATION_EVALUATION.value,
                ),
                status=CellStatus.PASS.value,
                value__gt="",
                row__deleted=False,
            )
            .order_by()
            .values_list("column__source_id", "column__dataset__organization_id")
            .distinct()
        )
        for source, org_id in affected:
            if not v2_is_on(org_id):
                continue
            try:
                metric_id = UUID(str(source).split("-sourceid-")[-1])
            except ValueError:
                continue
            metric = (
                UserEvalMetric.no_workspace_objects.filter(
                    id=metric_id, organization_id=org_id
                )
                .select_related("template", "pinned_version")
                .first()
            )
            if metric is None:
                continue
            if _asks_an_agent(metric.template) or _holds_agent(
                [
                    {"template_id": metric.template_id},
                    metric.pinned_version.config_snapshot
                    if metric.pinned_version
                    else {},
                ]
            ):
                with engine_group(Kind.EVAL_COLUMN, metric_id):
                    engine_for_eval(org_id)


def _evaluation_verdicts(
    metric_id: Any, organization_id: Any
) -> tuple[
    QuerySet[Cell], QuerySet[ExperimentRunItem], QuerySet[ExperimentSummaryResult]
]:
    """Its stored results, wherever they are: in a score column of the dataset, an
    experiment or an optimization, in recorded runs, and as summaries of runs.

    A failed row is no verdict: one that was refused before its judge started must not
    decide how the rest of a new column is graded.
    """
    columns = Column.no_workspace_objects.filter(
        Q(source_id=str(metric_id)) | Q(source_id__endswith=f"-sourceid-{metric_id}"),
        source__in=[
            SourceChoices.EVALUATION.value,
            SourceChoices.EXPERIMENT_EVALUATION.value,
            SourceChoices.OPTIMISATION_EVALUATION.value,
        ],
        # source_id has no index; this keeps the search to one customer's columns.
        dataset__organization_id=organization_id,
    )
    cells = Cell.no_workspace_objects.filter(
        _IsOneOf("column_id", ArraySubquery(columns.order_by().values("id"))),
        row__deleted=False,
        status=CellStatus.PASS.value,
        value__gt="",
    )
    # A promoted preview and the evaluation of a finished run store only these.
    runs = ExperimentRun.no_workspace_objects.filter(
        dataset_version__dataset__organization_id=organization_id,
        evaluator_versions__contains=[{"metric_id": str(metric_id)}],
    )
    run_items = ExperimentRunItem.no_workspace_objects.filter(
        _IsOneOf("run_id", ArraySubquery(runs.order_by().values("id"))),
        _JsonPathExists("score_refs", Value(_JUDGED % metric_id)),
    )
    summaries = ExperimentSummaryResult.objects.filter(
        binding_id=metric_id, status=ExperimentSummaryResult.Status.COMPLETED
    )
    return cells.order_by(), run_items, summaries


def _evaluation_has_verdicts(metric_id: Any, organization_id: Any) -> bool:
    """One query, which ends at the first result."""
    cells, run_items, summaries = _evaluation_verdicts(metric_id, organization_id)
    return (
        cells.values("id")
        .union(run_items.values("id"), summaries.values("id"), all=True)
        .exists()
    )


def _recorded_profile(value_infos: Any) -> Any:
    """The profile in the run record of a stored result, or None. It is read from the
    one place where a v2 judge puts it, never found in a text."""
    record = value_infos
    for key in ("metadata", "agent_metadata", "profile"):
        if isinstance(record, str):  # stored as JSON in the JSON of the cell
            try:
                record = json.loads(record)
            except ValueError:
                return None
        record = record.get(key) if isinstance(record, dict) else None
    return record


def _profile_of_copies(metric_id: Any, organization_id: Any) -> str | None:
    """The v2 profile that every result of an evaluation names in its record, or None.
    Results with and without a second look can stand in one group, because not every
    engine can take it. Such copies go on without.

    v2 judges store the row of a group before its first result. So results of theirs
    without a row are copies: rows that an experiment carried over from an earlier one,
    or a dataset made from an experiment. New rows go on with the grading of the copies.
    """
    cells, run_items, summaries = _evaluation_verdicts(metric_id, organization_id)
    # Old results are the ordinary case, and the first of them ends this.
    first = list(cells.values_list("value_infos", flat=True)[:1])
    profile = _recorded_profile(first[0]) if first else None
    if profile not in _V2_PROFILES:
        return None
    # These keep no record. A carried item has its record in the cell beside it.
    # (``contains`` is also false, and never NULL, for an item without the key.)
    own = run_items.exclude(metadata__contains={"carried": True})
    if summaries.exists() or own.exists():
        return None
    # In batches: a connection pool has no server-side cursors, and the records of a
    # large experiment are too much for one answer.
    ids = list(cells.values_list("id", flat=True))
    named = set()
    for start in range(0, len(ids), _RECORDS_PER_QUERY):
        batch = Cell.no_workspace_objects.filter(
            id__in=ids[start : start + _RECORDS_PER_QUERY]
        ).order_by()
        for value_infos in batch.values_list("value_infos", flat=True):
            profile = _recorded_profile(value_infos)
            if profile not in _V2_PROFILES:
                return None
            named.add(profile)
    return str(Profile.V2_LOOK if named == {Profile.V2_LOOK} else Profile.V2)


__all__ = [
    "ForeignGroup",
    "GroupUndecided",
    "agent_judge_is_v2",
    "engine_for_eval",
    "engine_group",
    "group_organization",
    "settings_of_children",
    "settle_group_inside",
    "stored_group",
    "v2_is_on",
    "v2_judge_profile",
]
