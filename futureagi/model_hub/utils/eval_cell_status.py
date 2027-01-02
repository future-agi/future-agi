"""
Helpers for transitioning eval cells to terminal states when a run stops or
fails. Kept here (not in model_hub.tasks.user_evaluation) so view and task
layers can both import it without pulling in the heavy runner imports
`user_evaluation.py` carries.
"""

from __future__ import annotations

import json
from itertools import islice

import structlog
from django.db import router, transaction
from django.db.models import Q

from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.experiments import ExperimentsTable

logger = structlog.get_logger(__name__)

_NON_SCORE_VALUES = frozenset({"", "ERROR", "ERR"})


def _parse_value_infos(raw) -> dict:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            pass
    return {}


def prior_score_value(cell) -> str | None:
    """Return a cell's existing non-error score value, or its latest archived score."""
    if cell is None:
        return None
    raw = getattr(cell, "value", None)
    if raw is not None and getattr(cell, "status", None) != CellStatus.ERROR.value:
        text = str(raw).strip()
        if text and text.upper() not in _NON_SCORE_VALUES:
            return str(raw)
    existing_info = _parse_value_infos(getattr(cell, "value_infos", None))
    preserved = existing_info.get("preserved_value")
    if preserved is not None:
        preserved_text = str(preserved).strip()
        if preserved_text and preserved_text.upper() not in _NON_SCORE_VALUES:
            return str(preserved)
    previous_scores = existing_info.get("previous_scores")
    if isinstance(previous_scores, list):
        for entry in reversed(previous_scores):
            if (
                not isinstance(entry, dict)
                or entry.get("status") == CellStatus.ERROR.value
            ):
                continue
            prev_val = entry.get("value")
            if prev_val is not None:
                prev_text = str(prev_val).strip()
                if prev_text and prev_text.upper() not in _NON_SCORE_VALUES:
                    return str(prev_val)
    return None


def start_eval_rerun(cells):
    """Do not turn error text into a verdict when losing the ERROR status.

    value_infos is stored as both JSON strings and objects. Only old errors
    need decoding. Keep the reset atomic with the transition to RUNNING.
    """
    from model_hub.services.agent_engine_groups import settle_before_reset

    with transaction.atomic():
        settle_before_reset(cells)
        errors = (
            cells.filter(status=CellStatus.ERROR.value)
            .select_for_update(of=("self",))
            .only("id", "value", "value_infos", "status")
            .order_by("id")
        )
        cells.exclude(status=CellStatus.ERROR.value).update(
            status=CellStatus.RUNNING.value
        )
        rows = errors.iterator(chunk_size=500)
        while batch := list(islice(rows, 500)):
            for cell in batch:
                cell.value = prior_score_value(cell)
                if cell.value is None:
                    cell.value_infos = {}
                cell.status = CellStatus.RUNNING.value
            Cell.objects.bulk_update(batch, ["value", "value_infos", "status"])


def merge_error_value_infos(
    existing_value_infos,
    new_info: dict,
    *,
    preserved_value: str | None = None,
) -> str:
    """Merge error metadata into cell value_infos while keeping prior score history."""
    existing = _parse_value_infos(existing_value_infos)
    merged = dict(new_info)
    if preserved_value is not None:
        merged["preserved_value"] = preserved_value
    if isinstance(existing.get("previous_scores"), list):
        merged.setdefault("previous_scores", existing["previous_scores"])
    return json.dumps(merged)


def mark_rerun_cells_failed(metric_id, row_ids, *, column_id=None) -> int:
    """Finish a failed selected-row future, including any stale paired reason.

    Unlike stopping an entire eval, this must not touch unselected rows or other
    metrics. Optimisation reruns target one explicit column. Database errors
    propagate so the caller can log them and keep finishing other rows; this
    helper must not hide them.
    """
    from model_hub.services.experiment_utils import is_user_eval_stopped

    if is_user_eval_stopped(metric_id):
        return 0

    columns = Column.objects.filter(deleted=False)
    if column_id is not None:
        columns = columns.filter(id=column_id)
    else:
        columns = columns.filter(
            source=SourceChoices.EVALUATION.value, source_id=str(metric_id)
        )
    column_ids = list(columns.values_list("id", flat=True))
    reason_ids = Column.objects.filter(
        source=SourceChoices.EVALUATION_REASON.value,
        source_id__in=[f"{col_id}-sourceid-{metric_id}" for col_id in column_ids],
        deleted=False,
    ).values_list("id", flat=True)
    reason = "Evaluation failed. Please rerun the evaluation."
    scores = Cell.objects.filter(
        row_id__in=row_ids,
        column_id__in=column_ids,
        deleted=False,
        status=CellStatus.RUNNING.value,
    )
    with transaction.atomic():
        cells = list(scores.select_for_update())
        for cell in cells:
            prior = prior_score_value(cell)
            cell.status = CellStatus.ERROR.value
            cell.value = prior if prior is not None else reason
            cell.value_infos = merge_error_value_infos(
                cell.value_infos, {"reason": reason}, preserved_value=prior
            )
        if cells:
            Cell.objects.bulk_update(cells, ["status", "value", "value_infos"])
        return len(cells) + Cell.objects.filter(
            row_id__in=[cell.row_id for cell in cells],
            column_id__in=reason_ids,
            deleted=False,
        ).update(
            status=CellStatus.ERROR.value,
            value=reason,
            value_infos=json.dumps({"reason": reason}),
        )


def _mark_eval_cells_stopped_in_db(
    user_eval_metric,
    *,
    eval_id: str,
    display: str,
    value_infos: str,
    dataset_ids=None,
    preserve_existing_values: bool = True,
) -> int:
    if dataset_ids is not None:
        target_dataset_ids = {did for did in dataset_ids if did is not None}
    else:
        target_dataset_ids = {user_eval_metric.dataset_id}
        if user_eval_metric.source_id:
            # Group-applied experiment metrics retain the source dataset, while
            # their result columns belong to the experiment's snapshot. Only
            # include a snapshot when this metric is linked to that experiment.
            experiments = ExperimentsTable.objects.filter(
                user_eval_template_ids=user_eval_metric,
                dataset_id=user_eval_metric.dataset_id,
                dataset__organization_id=user_eval_metric.organization_id,
                snapshot_dataset__organization_id=user_eval_metric.organization_id,
                snapshot_dataset__deleted=False,
                deleted=False,
            ).values_list("id", "snapshot_dataset_id")
            for experiment_id, snapshot_id in experiments:
                if str(experiment_id) == str(user_eval_metric.source_id):
                    target_dataset_ids.add(snapshot_id)

    updated = 0
    for dataset_id in target_dataset_ids:
        eval_column_ids = list(
            Column.objects.filter(
                Q(
                    source=SourceChoices.EVALUATION.value,
                    source_id=eval_id,
                )
                | Q(
                    source__in=[
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.OPTIMISATION_EVALUATION.value,
                    ],
                    source_id__endswith=f"-sourceid-{eval_id}",
                ),
                dataset_id=dataset_id,
                dataset__organization_id=user_eval_metric.organization_id,
                deleted=False,
            ).values_list("id", flat=True)
        )

        reason_column_ids = list(
            Column.objects.filter(
                source=SourceChoices.EVALUATION_REASON.value,
                source_id__endswith=f"-sourceid-{eval_id}",
                dataset_id=dataset_id,
                dataset__organization_id=user_eval_metric.organization_id,
                deleted=False,
            ).values_list("id", flat=True)
        )

        if eval_column_ids:
            eval_qs = Cell.objects.filter(
                column_id__in=eval_column_ids,
                dataset_id=dataset_id,
                row__dataset_id=dataset_id,
                deleted=False,
                status=CellStatus.RUNNING.value,
            )
            if preserve_existing_values:
                eval_cells = list(eval_qs)
                for cell in eval_cells:
                    preserved = prior_score_value(cell)
                    cell.value = preserved if preserved is not None else display
                    cell.status = CellStatus.ERROR.value
                    cell.value_infos = merge_error_value_infos(
                        cell.value_infos,
                        {"reason": display},
                        preserved_value=preserved,
                    )
                if eval_cells:
                    Cell.objects.bulk_update(
                        eval_cells, ["status", "value", "value_infos"]
                    )
                    updated += len(eval_cells)
            else:
                updated += eval_qs.update(
                    status=CellStatus.ERROR.value,
                    value=display,
                    value_infos=value_infos,
                )

        if reason_column_ids:
            updated += Cell.objects.filter(
                column_id__in=reason_column_ids,
                dataset_id=dataset_id,
                row__dataset_id=dataset_id,
                deleted=False,
                status=CellStatus.RUNNING.value,
            ).update(
                status=CellStatus.ERROR.value,
                value=display,
                value_infos=value_infos,
            )
    return updated


def mark_eval_cells_stopped(
    user_eval_metric,
    *,
    reason: str,
    dataset_ids=None,
    preserve_existing_values: bool = True,
) -> int:
    """Flip RUNNING cells of an eval (and its paired EVALUATION_REASON cells)
    to ERROR with a human-readable `reason`.

    When ``preserve_existing_values`` is True (the default), eval score cells
    that already carry a prior non-error score keep their prior ``value`` while
    recording ``reason`` and ``preserved_value`` in ``value_infos`` so failed
    re-runs never overwrite existing scores with bare ``ERROR``/``Err``.

    Covers:
    - Dataset evals: Column.source = EVALUATION, source_id = eval_id
    - Experiment evals: source = EXPERIMENT_EVALUATION, source_id ends with
      "-sourceid-{eval_id}"
    - Optimisation evals: source = OPTIMISATION_EVALUATION, same suffix
    - Paired reason columns for any of the above (source = EVALUATION_REASON,
      source_id ends with "-sourceid-{eval_id}")

    Safe to call multiple times and from any layer (views, tasks), including
    inside an active ``transaction.atomic()`` block (runs inside a savepoint
    when already in a transaction so a database error rolls back only the
    savepoint and leaves the caller's transaction usable). Never raises —
    failure to update cells must not mask the original error path that
    triggered the stop.

    Returns the number of cells updated.
    """
    try:
        if not user_eval_metric.dataset_id:
            return 0
        eval_id = str(user_eval_metric.id)
        value_infos = json.dumps({"reason": reason})
        display = reason[:500]

        using = router.db_for_write(Cell)
        if transaction.get_connection(using).in_atomic_block:
            with transaction.atomic(using=using):
                updated = _mark_eval_cells_stopped_in_db(
                    user_eval_metric,
                    eval_id=eval_id,
                    display=display,
                    value_infos=value_infos,
                    dataset_ids=dataset_ids,
                    preserve_existing_values=preserve_existing_values,
                )
        else:
            updated = _mark_eval_cells_stopped_in_db(
                user_eval_metric,
                eval_id=eval_id,
                display=display,
                value_infos=value_infos,
                dataset_ids=dataset_ids,
                preserve_existing_values=preserve_existing_values,
            )
        logger.info(
            "marked_eval_cells_stopped",
            eval_id=eval_id,
            cells_updated=updated,
            reason=reason,
        )
        return updated
    except Exception as exc:
        logger.warning(
            "failed_to_mark_eval_cells_stopped",
            eval_id=str(getattr(user_eval_metric, "id", None)),
            error=str(exc),
        )
        return 0
