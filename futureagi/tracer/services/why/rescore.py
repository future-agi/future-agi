"""Score a change explanation's eval again with the version before and the
version after its change.

When the eval an explanation is about changed itself, scoring the same rows
with both versions tells a change in how the eval measures from a change in
what it measures. ``estimate`` reads the sample and prices it, writing and
spending nothing. ``start`` starts one Instant eval run over the sample that
asks two copies of the eval, each pinned to one version. The run is priced and
checked against the organization's credits as every Instant eval run is, and
counts toward the runs an organization may have going at once.

The sample is up to ``SAMPLE_PER_WINDOW`` rows from each side of the onset:
before it over a window as long as the one after it, where the explanation's
window allows, as the change's split by service reads it. The rows are the
unit of the scored observations in the explanation's window.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import structlog
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplateVersion
from model_hub.utils.function_eval_params import valid_binding_config_shape
from tfc.ee_gates import is_jev_model, trace_retention_cutoff
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.instant_eval import InstantEvalRun
from tracer.models.why import (
    COMPLETED,
    FAILED,
    PENDING,
    RESCORE_CONFIG_KEY,
    RUNNING,
    WhyExplanation,
    WhyRescore,
)
from tracer.services import instant_eval_rows
from tracer.services import instant_eval_run as instant_run
from tracer.services.analysis_retention import source_time
from tracer.services.clickhouse.v2.query_builders.why_events import (
    RESCORE_ROW_COLUMNS,
    rescore_sample_query,
    rescore_targets_query,
)
from tracer.services.instant_eval_rows import RUN_MARKER
from tracer.services.why import events, explanations, lanes, series
from tracer.services.why.collectors import eval as eval_lane

# Rows read from each side of the onset.
SAMPLE_PER_WINDOW = 200
MAX_SAMPLE_PAGES = 4
BEFORE, AFTER = "before", "after"
SIDES = (BEFORE, AFTER)
OLD, NEW = "old", "new"
# Each row is answered by both versions.
QUESTIONS = 2
# A composite eval runs its parts from their own links, so a pin never applies.
COMPOSITE = "composite"

# Why a re-score was refused.
NOT_COMPLETED = "not_completed"
NOT_AN_EVAL = "not_an_eval"
NOT_FOUND = "not_found"
NO_CHANGE = "no_change"
VERSION_NOT_FOUND = "version_not_found"
SAME_VERSION = "same_version"
PIN_UNAVAILABLE = "pin_unavailable"
UNIT_NOT_SUPPORTED = "unit_not_supported"
EMPTY_SAMPLE = "empty_sample"
SAMPLE_LIMIT = "sample_limit"
JEV_KEY_MISSING = "jev_key_missing"
UNPRICED = "unpriced_evaluator"
TOO_LARGE = "instant_eval_too_large"
ALREADY_RESCORED = "already_rescored"
MESSAGES = {
    EMPTY_SAMPLE: "There are no eligible scored rows in this window.",
    SAMPLE_LIMIT: "Choose a shorter window to sample these rows.",
    JEV_KEY_MISSING: "Add the provider key before starting this run.",
    # The versions are the change's own, so there is nothing to choose: say
    # why it cannot run.
    UNPRICED: (
        "This eval's judge model has no fixed price per answer, so a re-score "
        "can't be estimated or charged here."
    ),
    TOO_LARGE: "This sample exceeds the row limit for one run.",
    NOT_COMPLETED: "This explanation hasn't finished yet.",
    NOT_AN_EVAL: "Only a change in an eval can be re-scored.",
    NOT_FOUND: "This eval is no longer in the project.",
    NO_CHANGE: "Nothing changed here to re-score around.",
    VERSION_NOT_FOUND: "That version of the eval isn't available here.",
    SAME_VERSION: "Choose two different versions.",
    PIN_UNAVAILABLE: "This eval can't run a chosen version.",
    UNIT_NOT_SUPPORTED: "This eval's rows can't be re-scored.",
    ALREADY_RESCORED: "This change already has a re-score running or finished.",
}
START_ERROR = "The re-score couldn't start. Try again."

logger = structlog.get_logger(__name__)


class Refused(ValueError):
    """The re-score can't be asked: ``code`` says why. Nothing was written."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or MESSAGES.get(code, code))
        self.code = code


class ConfirmRequired(Refused):
    def __init__(self, quote: dict) -> None:
        super().__init__("confirm_required", "Confirm the updated estimate.")
        self.quote = quote


class CreditsRefused(Exception):
    """The organization's credits don't cover the run. ``check`` is billing's
    answer and ``credits`` what the run would cost."""

    def __init__(self, check: Any, credits: float | None) -> None:
        super().__init__("Not enough credits for this re-score.")
        self.check = check
        self.credits = credits


class Busy(Exception):
    """The organization already has as many Instant eval runs going as it may
    have at once. ``runs`` are those runs."""

    def __init__(self, runs: list) -> None:
        super().__init__("Too many Instant eval runs in progress.")
        self.runs = runs


@dataclass(frozen=True)
class Plan:
    explanation: WhyExplanation
    config: CustomEvalConfig
    old: EvalTemplateVersion
    new: EvalTemplateVersion
    unit: str
    windows: dict[str, tuple[datetime, datetime]]


def _windows(explanation: WhyExplanation) -> dict[str, tuple[datetime, datetime]]:
    """Before and after the onset, from the explanation's snapshot."""
    change = explanations._change_back(explanation.result.get("change") or {})
    onset = explanations._onset(change)
    if onset is None:
        raise Refused(NO_CHANGE)
    start, end, _ = explanations._window(explanation)
    at = lanes.utc(onset["t"])
    before = (max(start, at - (end - at)), at)
    after = (at, end)
    if not (before[0] < before[1] and after[0] < after[1]):
        raise Refused(NO_CHANGE)
    return {BEFORE: before, AFTER: after}


def _config(explanation: WhyExplanation) -> CustomEvalConfig:
    """The eval the explanation is about, while it is still the project's
    own and not deleted."""
    metric = explanation.request.get("metric") or {}
    if metric.get("type") != series.EVAL_METRIC:
        raise Refused(NOT_AN_EVAL)
    try:
        # Unvalidated request JSON: any value, None included, goes to the lookup.
        metric_id: Any = metric.get("id")
        config: CustomEvalConfig | None = (
            CustomEvalConfig.no_workspace_objects.filter(
                id=metric_id,
                project_id=explanation.project_id,
                project__deleted=False,
            )
            .exclude(config__has_key=RESCORE_CONFIG_KEY)
            .select_related("eval_template", "project")
            .first()
        )
    except (ValidationError, ValueError):
        config = None
    if config is None:
        raise Refused(NOT_FOUND)
    return config


def _version(config: CustomEvalConfig, version: Any) -> EvalTemplateVersion:
    """A version of the eval's own template that its project may read, as
    the eval lane reads them. ``version`` is a version or its id."""
    version_id = getattr(version, "pk", version)
    scope = eval_lane._version_scope(config.project)
    try:
        found: EvalTemplateVersion | None = (
            EvalTemplateVersion.objects.filter(scope)
            .filter(id=version_id, eval_template_id=config.eval_template_id)
            .first()
        )
    except (ValidationError, ValueError):
        found = None
    if found is None:
        raise Refused(VERSION_NOT_FOUND)
    return found


def _unit(config, explanation, run) -> str:
    start, end, _ = explanations._window(explanation)
    output = explanation.request["metric"].get("output")
    if output not in {"PASS_FAIL", "SCORE"}:
        raise Refused(UNIT_NOT_SUPPORTED)
    targets = run(*rescore_targets_query(config.id, start, end, output))
    if not targets:
        raise Refused(EMPTY_SAMPLE)
    unit = f"{targets[0]['target_type']}s"
    if len(targets) != 1 or unit not in RESCORE_ROW_COLUMNS:
        raise Refused(UNIT_NOT_SUPPORTED)
    return unit


def check_startable(explanation: WhyExplanation) -> None:
    """Refuse when the explanation already has a re-score running or
    finished."""
    from tracer.services.why import rescore_results

    if not rescore_results.allowed(rescore_results.latest(explanation)):
        raise Refused(ALREADY_RESCORED)


def versions_for(explanation: WhyExplanation) -> tuple[str, str]:
    """``(old, new)``: the ids of the versions an explanation's own eval
    change moved between. The new one is the change's; the old one is the
    version it names before, else the version made just before the new one
    in its template, which is what the change altered. ``Refused`` when the
    explanation names no eval change of its own, or no earlier version."""
    result = explanation.result or {}
    events_by_id = {
        event.get("id"): event
        for event in result.get("events") or []
        if isinstance(event, dict)
    }
    cause = events_by_id.get(result.get("cause_event_id")) or {}
    raw_diff = cause.get("diff")
    diff = raw_diff if isinstance(raw_diff, dict) else {}
    new = diff.get("new_version_id")
    if cause.get("kind") != "eval" or not new:
        raise Refused(NO_CHANGE)
    old = diff.get("old_version_id")
    if old:
        return str(old), str(new)
    try:
        found = EvalTemplateVersion.objects.filter(id=new).first()
    except (ValidationError, ValueError):
        found = None
    if found is None:
        raise Refused(VERSION_NOT_FOUND)
    earlier = (
        EvalTemplateVersion.objects.filter(
            eval_template_id=found.eval_template_id,
            version_number__lt=found.version_number,
        )
        .order_by("-version_number")
        .values_list("id", flat=True)
        .first()
    )
    if earlier is None:
        raise Refused(VERSION_NOT_FOUND)
    return str(earlier), str(new)


def plan(explanation: WhyExplanation, old: Any, new: Any, *, run=None) -> Plan:
    """What a re-score of ``explanation`` from version ``old`` to ``new``
    reads, or ``Refused``. The explanation must have completed with a change
    in its own eval, and both versions belong to that eval's template."""
    if explanation.status != COMPLETED:
        raise Refused(NOT_COMPLETED)
    config = _config(explanation)
    if (
        config.eval_template.template_type == COMPOSITE
        or not valid_binding_config_shape(config.config)
    ):
        raise Refused(PIN_UNAVAILABLE)
    old_version, new_version = _version(config, old), _version(config, new)
    if old_version.pk == new_version.pk:
        raise Refused(SAME_VERSION)
    return Plan(
        explanation=explanation,
        config=config,
        old=old_version,
        new=new_version,
        windows=_windows(explanation),
        unit=_unit(config, explanation, run or events.connected_rows),
    )


def _sample_side(found, side, seen, cutoff, run):
    since, until = found.windows[side]
    page_size = SAMPLE_PER_WINDOW + len(seen)
    eligible = []
    cursor = None
    for _ in range(MAX_SAMPLE_PAGES):
        query = rescore_sample_query(
            found.config.id,
            found.unit,
            since,
            until,
            page_size + 1,
            found.explanation.request["metric"]["output"],
            after_row=cursor,
        )
        rows = run(*query)
        ids = [str(row["row_id"]) for row in rows[:page_size]]
        fresh = [key for key in ids if key not in seen]
        if fresh:
            facets = instant_eval_rows.read_facets(
                str(found.explanation.project_id), found.unit, fresh
            )
            for key in fresh:
                if key not in facets:
                    continue
                if cutoff is not None:
                    stamp = source_time(facets[key].get("source_created_at"))
                    if stamp is None or stamp < cutoff:
                        continue
                eligible.append(key)
                if len(eligible) == SAMPLE_PER_WINDOW:
                    return eligible
        if len(rows) <= page_size:
            if eligible:
                return eligible
            raise Refused(
                EMPTY_SAMPLE, f"No eligible {found.unit} remain {side} the change."
            )
        cursor = ids[-1]
    # Unread candidates remain. The window is not known to be empty.
    if eligible:
        return eligible
    raise Refused(SAMPLE_LIMIT)


def sample(found: Plan, run=None) -> dict[str, list[str]]:
    """Read up to SAMPLE_PER_WINDOW eligible rows per side in stable order."""
    run = run or events.connected_rows
    cutoff = trace_retention_cutoff(found.explanation.organization_id)
    before = _sample_side(found, BEFORE, set(), cutoff, run)
    after = _sample_side(found, AFTER, set(before), cutoff, run)
    return {BEFORE: before, AFTER: after}


def _minutes(rows: int) -> int:
    """About how long the run takes, at the rate Instant eval assumes."""
    from tracer.views.instant_eval_scale import _seconds

    return max(1, math.ceil(_seconds(rows, QUESTIONS) / 60))


def _binding(source, version):
    from evaluations.engine.instance import with_version_config
    from model_hub.utils.jev_templates import binding_model

    template = with_version_config(source.eval_template, version)
    model = binding_model(
        template, model=version.model or source.model, runtime_config=source.config
    )
    return CustomEvalConfig(eval_template=template, model=model, config=source.config)


def _quote(found, taken, *, starting=False):
    from tracer.views.instant_eval_scale import (
        row_count_allowed,
        row_count_needs_confirm,
    )

    rows = sum(len(ids) for ids in taken.values())
    if not row_count_allowed(rows):
        raise Refused(TOO_LARGE)
    bindings = [_binding(found.config, v) for v in (found.old, found.new)]
    if starting:
        _check_jev_key(found.config.project, bindings)
    if not all(is_jev_model(binding.model) for binding in bindings):
        # Other evaluators are metered from the result, not at a fixed answer rate.
        raise Refused(UNPRICED)
    rate = instant_run.credits_per_answer_for_org(found.explanation.organization)
    credits = None if rate is None else float(Decimal(str(rate)) * rows * QUESTIONS)
    refused = instant_run.check_credits(found.explanation.organization, credits)
    if refused is None:
        from tracer.ee_boundary import check_managed_jev_wallet
        from tracer.views import instant_eval_scale

        if instant_eval_scale._uses_managed_jev(found.config.project, bindings):
            refused = check_managed_jev_wallet(found.explanation.organization_id)
    quote = {
        "unit": found.unit,
        "rows": {side: len(taken[side]) for side in SIDES},
        "answers": rows * QUESTIONS,
        "credits_per_answer": rate,
        "credits": credits,
        "minutes": _minutes(rows),
        "allowed": refused is None,
        "needs_confirm": row_count_needs_confirm(rows),
    }
    return quote, refused


def estimate(explanation: WhyExplanation, old: Any, new: Any, *, run=None) -> dict:
    """Read and price the eligible sample without writing or spending credits."""
    return quote_for(plan(explanation, old, new, run=run), run=run)


def quote_for(found: Plan, *, run=None) -> dict:
    """``estimate`` for a plan already read."""
    quote: dict[str, Any]
    quote, _ = _quote(found, sample(found, run))
    return quote


def _pinned_copy(
    found: Plan, version: EvalTemplateVersion, rescore: WhyRescore, side: str
) -> CustomEvalConfig:
    """A copy of the eval pinned to ``version``, marked as this re-score's
    own so the eval lane leaves it out. Raises ``Refused`` when the pin would
    not run that version."""
    source = found.config
    name = source.name or source.eval_template.name or "Eval"
    short = str(rescore.id)[:8]
    marked = dict(source.config or {})
    marked[RESCORE_CONFIG_KEY] = {
        "rescore_id": str(rescore.id),
        "explanation_id": str(rescore.explanation_id),
        "source_config_id": str(source.id),
        "side": side,
    }
    # A long name is cut, never the suffix that keeps the two copies apart.
    suffix = f" · {side} v{version.version_number} · re-score {short}"
    copy = CustomEvalConfig.objects.create(
        eval_template=source.eval_template,
        name=f"{name[: 255 - len(suffix)]}{suffix}",
        config=marked,
        mapping=source.mapping,
        project=source.project,
        filters=source.filters,
        kb_id_id=source.kb_id_id,
        model=_binding(source, version).model,
        pinned_version=version,
    )
    pinned = copy.live_pinned_version()
    if pinned is None or pinned.pk != version.pk:
        raise Refused(PIN_UNAVAILABLE)
    return copy


class _Payload:
    """Hands back the body of the error a view check would send."""

    @staticmethod
    def custom_error_response(status_code, result, code=None):
        return result


def _check_jev_key(project, bindings) -> None:
    """Refuse when the eval runs on Jev and the organization has no key saved
    for it, as Instant eval's own start does: every row would fail."""
    from tracer.views import instant_eval_scale

    if instant_eval_scale._jev_key_missing(_Payload(), project, bindings) is not None:
        raise Refused(JEV_KEY_MISSING)


def _start_on_commit(task: EvalTask, rescore: WhyRescore) -> None:
    from tfc.temporal.eval_tasks.client import start_eval_task_workflow_sync

    def begin() -> None:
        try:
            start_eval_task_workflow_sync(task, replace_existing=False)
        except Exception:
            logger.exception(
                "why_rescore_workflow_start_failed",
                rescore_id=str(rescore.id),
                task_id=str(task.id),
            )
            # A failed start records no diagnosis.
            EvalTask.objects.filter(id=task.id).update(
                status=EvalTaskStatus.FAILED, failure_reason=None
            )
            WhyRescore.no_workspace_objects.filter(id=rescore.id).update(
                status=FAILED, error=START_ERROR
            )

    transaction.on_commit(begin)


def start(
    explanation: WhyExplanation,
    old: Any,
    new: Any,
    *,
    confirmed_rows: int | None = None,
    confirm: bool = False,
    user=None,
    run=None,
) -> WhyRescore:
    """Start the re-score: one Instant eval run over the sample, asking a
    copy of the eval pinned to ``old`` and one pinned to ``new``.

    Both pinned bindings must be priced per answer and covered by the
    organization's credits. Pass the accepted estimate's total as
    ``confirmed_rows`` and ``confirm=True`` above the confirmation threshold.
    ``ConfirmRequired.quote`` carries the new estimate if confirmation is
    needed. Everything is written in one transaction; dispatch follows commit.
    """
    from accounts.models.organization import Organization
    from tracer.views.instant_eval import INSTANT_TASK_PREFIX
    from tracer.views.instant_eval_scale import _active_runs, max_active

    found = plan(explanation, old, new, run=run)
    taken = sample(found, run)
    ids = taken[BEFORE] + taken[AFTER]
    rows = len(ids)
    quote, refused = _quote(found, taken, starting=True)
    if (
        not isinstance(confirmed_rows, int)
        or rows > confirmed_rows
        or (quote["needs_confirm"] and confirm is not True)
    ):
        raise ConfirmRequired(quote)
    credits = quote["credits"]
    if refused is not None:
        raise CreditsRefused(refused, credits)
    org = explanation.organization
    config = found.config
    project = config.project
    name = config.name or config.eval_template.name or "Eval"
    creator = user if getattr(user, "is_authenticated", False) else None
    with transaction.atomic():
        # Two starts at once both passed a count; the organization's row lock
        # serializes them, as it does Instant eval's own starts.
        Organization.objects.select_for_update(no_key=True).filter(id=org.id).first()
        check_startable(explanation)
        active = _active_runs(org)
        if len(active) >= max_active():
            raise Busy(active)
        rescore = WhyRescore.objects.create(
            explanation=explanation,
            organization_id=explanation.organization_id,
            workspace_id=explanation.workspace_id,
            created_by=creator,
            custom_eval_config=config,
            old_version=found.old,
            new_version=found.new,
            unit=found.unit,
            windows=explanations.plain(
                {
                    side: {
                        "start": found.windows[side][0],
                        "end": found.windows[side][1],
                        "row_ids": taken[side],
                    }
                    for side in SIDES
                }
            ),
            credits_estimate=credits,
            status=PENDING,
        )
        old_copy = _pinned_copy(found, found.old, rescore, OLD)
        new_copy = _pinned_copy(found, found.new, rescore, NEW)
        task = EvalTask.objects.create(
            project=project,
            name=f"{INSTANT_TASK_PREFIX} · Re-score {name}"[:255],
            filters={
                "project_id": str(project.id),
                RUN_MARKER: True,
                "instant_config_ids": [str(old_copy.id), str(new_copy.id)],
                "instant_ids": ids,
            },
            sampling_rate=100,
            spans_limit=rows,
            run_type=RunType.HISTORICAL,
            row_type=found.unit,
            status=EvalTaskStatus.PENDING,
            last_run=timezone.now(),
        )
        task.evals.set([old_copy, new_copy])
        InstantEvalRun.objects.create(
            eval_task=task,
            project=project,
            organization=org,
            created_by=creator,
            unit=found.unit,
            row_type=found.unit,
            filters=[],
            population=rows,
            population_is_lower_bound=False,
            sample_size=None,
            rows_requested=rows,
            questions=QUESTIONS,
            credits_estimate=credits or 0,
            # Its answers are recorded as they land.
            answers_synced=True,
        )
        rescore.old_config, rescore.new_config = old_copy, new_copy
        rescore.eval_task, rescore.status = task, RUNNING
        rescore.save(
            update_fields=[
                "old_config",
                "new_config",
                "eval_task",
                "status",
                "updated_at",
            ]
        )
        _start_on_commit(task, rescore)
    return rescore
