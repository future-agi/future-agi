"""Keep canonical run evaluator metadata in sync with post-run evaluations.

The classic experiment evaluator path writes score cells. Native experiment runs
also expose their immutable evaluator bindings through the Results catalog; when
an eval is added after a run finished, that binding must include the new metric
before the scorer starts so the cell write-through can persist score evidence.
Scores that already sit in the experiment's result cells are copied onto the runs
as well, so an evaluation reaches Results and Leaderboards whichever came first.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from uuid import UUID

import structlog

from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.services.evaluator_comparison_identity import (
    comparison_keys,
    finalize_comparison_identities,
)
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.native_eval_score_sync import (
    EvalOutcome,
    sync_native_eval_scores,
)

logger = structlog.get_logger(__name__)

_SCORE_BATCH = 1000


def _result_columns(
    experiment: ExperimentsTable, metric: UserEvalMetric
) -> Iterable[tuple[UUID, UUID, UUID]]:
    """(result column, variant, output column) for each variant the metric scores."""
    suffix = f"-sourceid-{metric.id}"
    dataset_ids = {experiment.dataset_id, experiment.snapshot_dataset_id} - {None}
    for column_id, source_id in Column.no_workspace_objects.filter(
        dataset_id__in=dataset_ids,
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id__endswith=suffix,
        deleted=False,
    ).values_list("id", "source_id"):
        scored = (source_id or "").removesuffix(suffix)
        try:
            yield column_id, UUID(scored[:36]), UUID(scored[37:])
        except ValueError:
            # An earlier table's column names no output column: nothing to join.
            continue


def _response(value_infos: object) -> object:
    if not isinstance(value_infos, str):
        return value_infos
    try:
        return json.loads(value_infos)
    except ValueError:
        return {}


def _fill(experiment, metric, variant_id, output_column_id, batch, override) -> int:
    if not batch:
        return 0
    return sync_native_eval_scores(
        experiment_id=experiment.id,
        metric_id=metric.id,
        outcomes=batch,
        output_column_id=output_column_id,
        variant_id=variant_id,
        choice_override=override,
        only_missing=True,
    )


def backfill_metric_scores(experiment: ExperimentsTable, metric: UserEvalMetric) -> int:
    """Copy the metric's finished result cells onto the experiment's recorded runs.

    Idempotent: an item that already carries the score is left as it is.
    """
    from evaluations.engine.instance import choice_score_override

    # The binding's own choice scores win over the version's, as when it scored.
    override = choice_score_override(metric.config) or {}
    updated = 0
    for column_id, variant_id, output_column_id in _result_columns(experiment, metric):
        cells = (
            Cell.no_workspace_objects.filter(
                column_id=column_id,
                deleted=False,
                status__in=(CellStatus.PASS.value, CellStatus.ERROR.value),
            )
            .order_by("row_id")
            .values_list("row_id", "value", "value_infos", "status")
        )
        batch: dict[UUID, EvalOutcome] = {}

        for row_id, value, value_infos, status in cells.iterator(chunk_size=2000):
            batch[row_id] = EvalOutcome(value, _response(value_infos), status)
            if len(batch) >= _SCORE_BATCH:
                updated += _fill(
                    experiment, metric, variant_id, output_column_id, batch, override
                )
                batch = {}
        updated += _fill(
            experiment, metric, variant_id, output_column_id, batch, override
        )
    return updated


def _without_key_clash(run: ExperimentRun, additions: list[dict]) -> list[dict]:
    """Keep a run's comparison keys unique when the added eval equals a pinned one."""
    taken = set(comparison_keys(run).values())
    sealed: list[dict] = finalize_comparison_identities(additions, taken=taken)
    return sealed


def append_metric_to_recorded_runs(
    experiment: ExperimentsTable, metric: UserEvalMetric
) -> int:
    """Append ``metric`` to every live native run already recorded for an experiment.

    A run's evaluator list is the source of truth for ``metric_defs`` and for the
    native cell-to-``ExperimentRunItem.score_refs`` write-through.  The helper is
    deliberately a no-op for legacy runs without a native binding: those runs
    have no canonical Results catalog entry to update. Scores the metric already
    has in the experiment's result cells are copied onto those runs.
    """

    from model_hub.services.native_run_binding import native_evaluator_pins

    updated = 0
    runs = (
        ExperimentRun.no_workspace_objects.select_for_update(of=("self",))
        .select_related("native_binding__snapshot")
        .filter(
            experiment=experiment,
            deleted=False,
            # A running admission has an immutable evaluator census that its
            # worker is actively using.  Post-run additions are appended only
            # after that run reaches a terminal state.
            status__in=(
                ExperimentRun.Status.PARTIAL,
                ExperimentRun.Status.COMPLETED,
                ExperimentRun.Status.FAILED,
                ExperimentRun.Status.CANCELLED,
            ),
        )
    )
    for run in runs:
        pins = (
            run.evaluator_versions if isinstance(run.evaluator_versions, list) else []
        )
        if any(
            isinstance(pin, dict) and str(pin.get("metric_id")) == str(metric.id)
            for pin in pins
        ):
            continue
        binding = getattr(run, "native_binding", None)
        if binding is None:
            continue
        try:
            additions = native_evaluator_pins(
                [metric],
                experiment.dataset,
                binding.snapshot,
                workspace=experiment.dataset.workspace,
            )
            additions = _without_key_clash(run, additions)
        except (RunWriteError, ValueError, TypeError) as exc:
            # A post-run eval must remain visible in the classic experiment grid
            # even when an old run cannot accept a canonical native pin.  Do not
            # make the add-eval request fail after its cell columns are created.
            logger.warning(
                "additional_eval_run_pin_skipped",
                experiment_id=str(experiment.id),
                run_id=str(run.id),
                metric_id=str(metric.id),
                error=str(exc),
            )
            continue
        if not additions:
            continue
        run.evaluator_versions = [*pins, *additions]
        run.save(update_fields=["evaluator_versions", "updated_at"])
        updated += 1
    if updated:
        backfill_metric_scores(experiment, metric)
    return updated
