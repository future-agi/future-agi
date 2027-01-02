"""Score labelled rows with another judge model.

The scores are an ordinary dataset evaluation: the source evaluation's evaluator,
inputs and settings with only the model changed, run, checked and charged by the
dataset rerun task. The Agreement report then reads them like any stored score.
"""

import time
from dataclasses import dataclass
from typing import Any

import structlog
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, ValidationError

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.services.eval_agreement import (
    agreement_report,
    find_judge_binding,
    result_column,
    stored_verdicts,
)
from model_hub.utils.eval_result_columns import infer_eval_result_column_data_type

logger = structlog.get_logger(__name__)

MAX_SCORING_ROWS = 500
# The rerun task clears its rows when it starts, so it gets a few at a time: a
# lost worker then costs the calls of one batch.
BATCH_ROWS = 25
# Then another pass goes on, as one activity may run for an hour.
PASS_SECONDS = 1500


class JudgeScoringUnavailable(APIException):
    status_code = 503
    default_detail = "The scoring could not be started. Nothing was charged. Try again."


@dataclass(frozen=True)
class ScoringPlan:
    template: EvalTemplate
    binding: UserEvalMetric
    model: str
    config: dict[str, Any]
    label_type: str
    pairs: list[dict[str, Any]]
    rescore: bool


def plan_judge_scoring(
    organization, workspace, template_id, data, *, datasets, authorize
) -> ScoringPlan:
    """Resolve what to score, or refuse before anything is written or charged."""
    params = {**data, "compare_judge_model": data["compare_judge_model"].strip()}
    rescore = params.pop("rescore", False)
    report = agreement_report(
        organization,
        workspace,
        template_id,
        params,
        include_pairs=True,
        datasets=datasets,
    )["report"]
    if report is None:
        raise NotFound("Label source not found.")
    authorize(report["dataset_id"], "run")
    if "compare" not in report:
        raise ValidationError("Judges are compared on verdicts, not on numbers.")
    binding = (
        UserEvalMetric.no_workspace_objects.select_related("template", "dataset")
        .filter(pk=report["binding_id"], deleted=False)
        .first()
    )
    if binding is None:
        raise NotFound("Label source not found.")
    model = params["compare_judge_model"]
    source = binding.config if isinstance(binding.config, dict) else {}
    run_config = source.get("run_config")
    config = {key: value for key, value in source.items() if key != "model"}
    # A run reads the binding's run settings before its model field.
    config["run_config"] = {
        **(run_config if isinstance(run_config, dict) else {}),
        "model": model,
    }
    config.setdefault("reason_column", True)
    plan = ScoringPlan(
        template=binding.template,
        binding=binding,
        model=model,
        config=config,
        label_type=report["label_type"],
        pairs=report["compared_pairs"],
        rescore=rescore,
    )
    if not plan.pairs:
        raise ValidationError("No labelled row can be scored.")
    rows = rows_to_score(
        plan, find_judge_binding(binding, binding.template, plan.model)
    )
    if len(rows) > MAX_SCORING_ROWS:
        raise ValidationError(
            f"{len(rows)} rows need a score. One comparison scores at most "
            f"{MAX_SCORING_ROWS} rows; run {binding.template.name} with {model} on "
            "the dataset to score them all."
        )
    return plan


def rows_to_score(plan, sibling) -> list[str]:
    """The rows without a stored score, or all of them for a rescore. A row that is
    being scored is never sent twice."""
    states = stored_verdicts(sibling, plan.label_type, plan.pairs)
    done = {"running"} if plan.rescore else {"running", "scored"}
    return [
        pair["row_id"]
        for pair in plan.pairs
        if states.get(pair["row_id"], {}).get("state") not in done
    ]


def _free_name(dataset, binding, model):
    base = f"{binding.name[:200]} ({model})"
    taken = set(
        UserEvalMetric.no_workspace_objects.filter(
            dataset=dataset, name__startswith=base, deleted=False
        ).values_list("name", flat=True)
    )
    name, number = base, 2
    while name in taken:
        name, number = f"{base} {number}", number + 1
    return name


def _columns(dataset, metric, template):
    """The evaluation's result column, created with its reason column as the
    dataset's own run creates them."""
    column = result_column(metric)
    if column is not None:
        return column
    column = Column.objects.create(
        name=metric.name,
        data_type=infer_eval_result_column_data_type(template),
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        dataset=dataset,
        status=StatusType.RUNNING.value,
    )
    reason = Column.objects.create(
        name=f"{metric.name}-reason",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION_REASON.value,
        source_id=f"{column.id}-sourceid-{metric.id}",
        dataset=dataset,
    )
    added = [str(column.id), str(reason.id)]
    dataset.column_order = [*(dataset.column_order or []), *added]
    dataset.column_config = {
        **(dataset.column_config or {}),
        **{key: {"is_visible": True, "is_frozen": None} for key in added},
    }
    dataset.save(update_fields=["column_order", "column_config"])
    return column


def _mark_running(dataset, column, row_ids) -> set[str]:
    """Mark the rows as being scored. Returns those that had a score: it stays in
    the cell until the rerun task starts on the row."""
    now = timezone.now()
    cells = Cell.objects.filter(
        dataset=dataset, column=column, row_id__in=row_ids, deleted=False
    )
    before = {
        str(row_id): status for row_id, status in cells.values_list("row_id", "status")
    }
    from model_hub.services.agent_engine_groups import settle_before_reset

    settle_before_reset(cells)
    # updated_at tells a cell being scored from one whose worker is gone.
    cells.update(status=CellStatus.RUNNING.value, updated_at=now)
    Cell.objects.bulk_create(
        [
            Cell(
                dataset=dataset,
                column=column,
                row_id=row_id,
                status=CellStatus.RUNNING.value,
                value_infos={},
            )
            for row_id in row_ids
            if row_id not in before
        ]
    )
    return {row_id for row_id in before if before[row_id] == CellStatus.PASS.value}


def _dispatch(metric_id, row_ids, actor_user_id) -> None:
    from model_hub.tasks.judge_scoring import score_judge_rows

    score_judge_rows.apply_async(
        args=(str(metric_id), list(row_ids), str(actor_user_id))
    )


def run_judge_scoring(metric_id, row_ids, actor_user_id) -> str:
    """Score the rows that are marked as being scored, a batch at a time.

    A row with a result is no longer marked, nor is one a person stopped: when
    this job is tried again it is not sent, or charged, a second time.
    """
    from model_hub.utils.eval_cell_status import mark_rerun_cells_failed
    from model_hub.views.develop_dataset import run_evaluation_task

    started = time.monotonic()
    marked = Cell.objects.filter(
        column__source=SourceChoices.EVALUATION.value,
        column__source_id=str(metric_id),
        column__deleted=False,
        row_id__in=row_ids,
        status=CellStatus.RUNNING.value,
        deleted=False,
    )
    sent: set[str] = set()
    while True:
        waiting = [
            str(row_id)
            for row_id in marked.order_by("row__order", "row_id").values_list(
                "row_id", flat=True
            )
            if str(row_id) not in sent
        ]
        if not waiting:
            return "done"
        if sent and time.monotonic() - started > PASS_SECONDS:
            _dispatch(metric_id, waiting, actor_user_id)
            return "continued"
        # They wait for this job, not for a worker that is gone.
        marked.filter(row_id__in=waiting).update(updated_at=timezone.now())
        batch = waiting[:BATCH_ROWS]
        sent.update(batch)
        run_evaluation_task(
            {
                "metric_ids": [str(metric_id)],
                "row_ids": batch,
                "actor_user_id": str(actor_user_id),
            }
        )
        # The task ends without an error of its own when it could not run.
        left = marked.filter(row_id__in=batch).values_list("row_id", flat=True)
        if left:
            mark_rerun_cells_failed(str(metric_id), list(left))


def start_judge_scoring(plan: ScoringPlan, user) -> dict[str, Any]:
    """Create or reuse the evaluation, then queue only the rows it owes a score."""
    from model_hub.utils.eval_cell_status import mark_rerun_cells_failed

    binding = plan.binding
    with transaction.atomic():
        # Serializes two people, or two clicks, asking for the same scores.
        dataset = Dataset.no_workspace_objects.select_for_update().get(
            pk=binding.dataset_id
        )
        metric = find_judge_binding(binding, plan.template, plan.model)
        if metric is None:
            metric = UserEvalMetric.objects.create(
                name=_free_name(dataset, binding, plan.model),
                organization_id=binding.organization_id,
                workspace_id=binding.workspace_id,
                dataset=dataset,
                template=plan.template,
                config=plan.config,
                model=plan.model,
                kb_id=binding.kb_id,
                pinned_version_id=binding.pinned_version_id,
                error_localizer=False,
                # Not "NotStarted": the dataset poller would score every row.
                status=StatusType.INACTIVE.value,
                user=user,
            )
        row_ids = rows_to_score(plan, metric)
        if row_ids:
            column = _columns(dataset, metric, plan.template)
            scored = _mark_running(dataset, column, row_ids)
    if row_ids:
        try:
            _dispatch(metric.id, row_ids, user.id)
        except Exception as exc:
            logger.exception("judge_scoring_not_queued", metric_id=str(metric.id))
            # Nothing ran: a row that had a score still has it.
            Cell.objects.filter(
                dataset=dataset, column=column, row_id__in=scored, deleted=False
            ).update(status=CellStatus.PASS.value)
            mark_rerun_cells_failed(
                str(metric.id), [row_id for row_id in row_ids if row_id not in scored]
            )
            raise JudgeScoringUnavailable() from exc
    return {
        "binding_id": str(metric.id),
        "evaluation_name": metric.name,
        "judge_model": plan.model,
        "queued": len(row_ids),
    }
