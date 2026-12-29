"""Keep canonical run evaluator metadata in sync with post-run evaluations.

The classic experiment evaluator path writes score cells. Native experiment runs
also expose their immutable evaluator bindings through the Results catalog; when
an eval is added after a run finished, that binding must include the new metric
before the scorer starts so the cell write-through can persist score evidence.
"""

from __future__ import annotations

import structlog
from django.db import transaction

from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.services.experiment_run_writes import RunWriteError

logger = structlog.get_logger(__name__)


def append_metric_to_recorded_runs(
    experiment: ExperimentsTable, metric: UserEvalMetric
) -> int:
    """Append ``metric`` to every live native run already recorded for an experiment.

    A run's evaluator list is the source of truth for ``metric_defs`` and for the
    native cell-to-``ExperimentRunItem.score_refs`` write-through.  The helper is
    deliberately a no-op for legacy runs without a native binding: those runs
    have no canonical Results catalog entry to update.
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
        pins = run.evaluator_versions if isinstance(run.evaluator_versions, list) else []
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
    return updated
