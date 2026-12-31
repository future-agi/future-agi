"""Reruns asked for while a run of the experiment is going.

The request is checked and accepted, and WaitThenRerunWorkflow starts it when
the going run has ended, so the run keeps its pinned settings and outputs. A
Stop ends the waiting reruns with the run: they carry the prefix a Stop looks
for, and one that is missed finds the experiment Cancelled and starts nothing.
"""

import json
import time
from uuid import NAMESPACE_URL, uuid5

import structlog
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Dataset, Row
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentRun,
    ExperimentsTable,
)

logger = structlog.get_logger(__name__)

WAIT = "WAIT"  # the run is going, or whether it is could not be read
QUIET = "QUIET"  # marked as going, but no workflow of it is running
DONE = "DONE"  # started, or nothing is left to start

_GOING = (StatusType.QUEUED.value, StatusType.RUNNING.value)
_REQUEST_FIELDS = (
    "source_ids",
    "cells",
    "user_eval_metric_ids",
    "failed_only",
    "max_concurrent_rows",
    "source_runs",
    "full_rerun",
)


#: On the snapshot's dataset_config while accepted reruns wait: their workflow
#: IDs, and until when they count without another look.
MARK_KEY = "experiment_waiting_reruns"
# A workflow looks again every few seconds. One that is lost must not keep its
# experiment running for good.
MARK_SECONDS = 15 * 60
# Statuses that already say what a waiting rerun would.
_SAID_BY_STATUS = (*_GOING, StatusType.CANCELLED.value)


class WaitingRerunNotStarted(Exception):
    """The rerun could not be started now; the activity tries again."""


def rerun_waits():
    """Whether an accepted rerun of an experiment (the outer row) still waits."""
    return Exists(
        Dataset.no_workspace_objects.filter(
            pk=OuterRef("snapshot_dataset_id"),
            **{f"dataset_config__{MARK_KEY}__until__gt": time.time()},
        )
    )


def _recorded_runs_for(experiment_ref):
    """Live recorded runs for an experiment, excluding one-row quick tests."""
    return ExperimentRun.no_workspace_objects.filter(
        Q(experiment_id=experiment_ref)
        & (Q(metadata__kind__isnull=True) | ~Q(metadata__kind="quick_test")),
    )


def _recorded_run_status_q(*, failed):
    """Match a run's effective failure, ignoring HTTP recording-only errors."""
    recording_error = Q(metadata___futureagi_run_write__has_key="http_recording_error")
    if failed:
        return Q(status=ExperimentRun.Status.FAILED.value) & ~recording_error
    return ~Q(status=ExperimentRun.Status.FAILED.value) | recording_error


def with_failed_recorded_runs(queryset):
    """Annotate the two facts needed to project a completed experiment status."""
    runs = _recorded_runs_for(OuterRef("pk"))
    return queryset.annotate(
        shown_has_recorded_runs=Exists(runs),
        shown_has_non_failed_recorded_runs=Exists(
            runs.filter(_recorded_run_status_q(failed=False))
        ),
    )


def shown_status(experiment):
    """The status an answer gives for this experiment.

    Between the run that was going and an accepted rerun the experiment is
    Running, not Completed: whoever waits for the end reads the results of
    both. The stored status stays what the last run left, so the rerun, or any
    other edit, can start.
    """
    status = experiment.status
    if status in _SAID_BY_STATUS:
        return status
    waits = getattr(experiment, "rerun_waits", None)
    if waits is None:
        # Both in one read: the rerun may start between two.
        current = (
            ExperimentsTable.no_workspace_objects.filter(pk=experiment.pk)
            .annotate(
                rerun_waits=rerun_waits(),
                shown_has_recorded_runs=Exists(_recorded_runs_for(OuterRef("pk"))),
                shown_has_non_failed_recorded_runs=Exists(
                    _recorded_runs_for(OuterRef("pk")).filter(
                        _recorded_run_status_q(failed=False)
                    )
                ),
            )
            .values_list(
                "status",
                "rerun_waits",
                "shown_has_recorded_runs",
                "shown_has_non_failed_recorded_runs",
            )
            .first()
        )
        if current is None:
            return status
        status, waits, has_runs, has_non_failed = current
    else:
        has_runs = getattr(experiment, "shown_has_recorded_runs", None)
        has_non_failed = getattr(experiment, "shown_has_non_failed_recorded_runs", None)
        if has_runs is None or has_non_failed is None:
            current = (
                with_failed_recorded_runs(
                    ExperimentsTable.no_workspace_objects.filter(pk=experiment.pk)
                )
                .values_list(
                    "shown_has_recorded_runs", "shown_has_non_failed_recorded_runs"
                )
                .first()
            )
            has_runs, has_non_failed = current or (False, False)
    if waits and status not in _SAID_BY_STATUS:
        return StatusType.RUNNING.value
    if status == StatusType.COMPLETED.value and has_runs and not has_non_failed:
        return StatusType.FAILED.value
    return status


def shown_status_in(statuses):
    """The condition for experiments whose ``shown_status`` is one of these."""
    waits = Q(rerun_waits()) & ~Q(status__in=_SAID_BY_STATUS)
    runs = _recorded_runs_for(OuterRef("pk"))
    all_recorded_runs_failed = Q(
        Exists(runs.filter(_recorded_run_status_q(failed=True)))
    ) & ~Q(Exists(runs.filter(_recorded_run_status_q(failed=False))))
    failed_projection = Q(status=StatusType.COMPLETED.value) & all_recorded_runs_failed
    shown = (Q(status__in=statuses) & ~failed_projection) & ~waits
    if StatusType.RUNNING.value in statuses:
        shown |= waits
    if StatusType.FAILED.value in statuses:
        shown |= failed_projection & ~waits
    return shown


def _marks_of(config):
    marks = (config or {}).get(MARK_KEY) or {}
    return marks.get("workflow_ids", []), marks.get("until", 0)


def _mark_waiting(experiment_id, workflow_id):
    """Note that this rerun waits; whether it was not noted before."""
    with transaction.atomic():
        snapshot, status = _locked_snapshot(experiment_id)
        # A Stop has ended the waiting reruns.
        if snapshot is None or status == StatusType.CANCELLED.value:
            return False
        workflow_ids, _ = _marks_of(snapshot.dataset_config)
        snapshot.dataset_config = {
            **(snapshot.dataset_config or {}),
            MARK_KEY: {
                "workflow_ids": sorted({*workflow_ids, workflow_id}),
                "until": time.time() + MARK_SECONDS,
            },
        }
        snapshot.save(update_fields=["dataset_config"])
        return workflow_id not in workflow_ids


def _keep_marked(experiment_id, workflow_id):
    """Note it again when a third of its time has passed, or the note is gone."""
    config = (
        Dataset.no_workspace_objects.filter(experiment_snapshots__id=experiment_id)
        .values_list("dataset_config", flat=True)
        .first()
    )
    workflow_ids, until = _marks_of(config)
    if workflow_id not in workflow_ids or until - time.time() < MARK_SECONDS * 2 / 3:
        _mark_waiting(experiment_id, workflow_id)


def end_waiting(experiment_id, workflow_id=None):
    """This rerun waits no more, or with no ID, none of the experiment does."""
    with transaction.atomic():
        snapshot, _ = _locked_snapshot(experiment_id)
        if snapshot is None or MARK_KEY not in (snapshot.dataset_config or {}):
            return
        config = dict(snapshot.dataset_config)
        workflow_ids, until = _marks_of(config)
        left = [mark for mark in workflow_ids if workflow_id and mark != workflow_id]
        if left:
            config[MARK_KEY] = {"workflow_ids": left, "until": until}
        else:
            del config[MARK_KEY]
        snapshot.dataset_config = config
        snapshot.save(update_fields=["dataset_config"])


def _locked_snapshot(experiment_id):
    """The experiment's snapshot, locked, and the status read after that."""
    experiments = ExperimentsTable.no_workspace_objects.filter(id=experiment_id)
    snapshot_id = experiments.values_list("snapshot_dataset_id", flat=True).first()
    snapshot = (
        Dataset.no_workspace_objects.select_for_update().filter(id=snapshot_id).first()
        if snapshot_id
        else None
    )
    return snapshot, experiments.values_list("status", flat=True).first()


def queue_waiting_rerun(experiment, data, *, workspace, user, new_metric_ids=()):
    """Start the workflow that waits for the going run; returns its ID.

    The same request sent again joins the one that waits. ``new_metric_ids``
    are evaluations saved with this request: one that a run has scored on every
    output by then is not scored a second time.
    """
    from model_hub.services.experiment_submit import request_hash
    from tfc.temporal.experiments import start_wait_then_rerun_workflow
    from tfc.temporal.experiments.client import waiting_rerun_workflow_id

    request = json.loads(
        json.dumps(
            {key: data[key] for key in _REQUEST_FIELDS if key in data}, default=str
        )
    )
    could_write = bool(workspace and user.can_write_to_workspace(workspace))
    request_digest = request_hash(request, "waiting")[:16]
    workflow_id = waiting_rerun_workflow_id(str(experiment.id), request_digest)
    # Before the start: the workflow ends the note when it has nothing to wait
    # for, and that may be at once.
    noted = _mark_waiting(experiment.id, workflow_id)
    try:
        return start_wait_then_rerun_workflow(
            experiment_id=str(experiment.id),
            request=request,
            request_digest=request_digest,
            workspace_id=str(workspace.id) if workspace else None,
            user_id=str(user.id),
            could_write=could_write,
            new_metric_ids=[str(metric_id) for metric_id in new_metric_ids],
        )
    except Exception:
        if noted:
            end_waiting(experiment.id, workflow_id)
        raise


def start_waiting_rerun(
    *,
    experiment_id,
    request,
    workspace_id,
    user_id,
    could_write,
    new_metric_ids,
    execution_key,
    take_over=False,
):
    """One look of the waiting workflow: WAIT, QUIET or DONE.

    ``execution_key`` names this rerun (its workflow ID, a colon and the run
    ID), so a repeated look after a lost answer finds the rerun it started.
    With ``take_over`` a run that is only marked as going is ended first.
    """
    from tfc.routers import force_primary

    workflow_id = execution_key.rpartition(":")[0]
    with force_primary():
        outcome = _look(
            experiment_id,
            request,
            workspace_id,
            user_id,
            could_write,
            new_metric_ids,
            execution_key,
            take_over,
        )
        # After the rerun has marked the experiment as going itself.
        if outcome == DONE:
            end_waiting(experiment_id, workflow_id)
        else:
            _keep_marked(experiment_id, workflow_id)
    return outcome


def _look(
    experiment_id,
    request,
    workspace_id,
    user_id,
    could_write,
    new_metric_ids,
    execution_key,
    take_over,
):
    from model_hub.services.experiment_submit import run_is_going
    from tfc.temporal.experiments.client import experiment_run_is_live

    experiment = _waiting_experiment(experiment_id)
    if experiment is None:
        return DONE
    started = _started_admission(experiment, execution_key)
    if started is not None:
        return _admit(experiment_id, started)
    if run_is_going(experiment):
        live = experiment_run_is_live(experiment_id)
        if live is not False:
            return WAIT
        if not take_over:
            return QUIET
        _end_run_without_workflow(experiment)
    outcome, admission_id = _start(
        experiment_id,
        request,
        workspace_id,
        user_id,
        could_write,
        new_metric_ids,
        execution_key,
    )
    if admission_id is not None:
        return _admit(experiment_id, admission_id)
    return outcome


def _waiting_experiment(experiment_id, *, locked=False):
    """The experiment, or None when it is deleted or was stopped."""
    experiments = ExperimentsTable.no_workspace_objects.filter(id=experiment_id)
    if locked:
        # The order of every admission: dataset, then experiment.
        dataset_id = experiments.values_list("dataset_id", flat=True).first()
        if (
            dataset_id is None
            or Dataset.no_workspace_objects.select_for_update()
            .filter(id=dataset_id)
            .first()
            is None
        ):
            return None
        experiments = experiments.select_for_update()
    experiment = experiments.first()
    if experiment is None or experiment.status == StatusType.CANCELLED.value:
        return None
    return experiment


def _started_admission(experiment, execution_key):
    from model_hub.services.experiment_submit import _admission_records

    config = (
        Dataset.no_workspace_objects.filter(id=experiment.snapshot_dataset_id)
        .values_list("dataset_config", flat=True)
        .first()
    )
    return next(
        (
            admission_id
            for admission_id, record in _admission_records(config).items()
            if record.get("execution_key") == execution_key
        ),
        None,
    )


def _admit(experiment_id, admission_id):
    from model_hub.services.experiment_submit import (
        SubmissionCancelled,
        admit_submission,
        cancel_pending_submission,
    )
    from model_hub.services.experiment_target_admission import AgentTargetNotQualified

    try:
        admit_submission(experiment_id, admission_id)
    except SubmissionCancelled:
        return DONE
    except AgentTargetNotQualified:
        logger.warning("waiting_rerun_target_refused", experiment_id=experiment_id)
        cancel_pending_submission(experiment_id)
    return DONE


def _end_run_without_workflow(experiment):
    """End what a lost workflow left marked as running, as its own cleanup does."""
    from model_hub.services.experiment_submit import state_of
    from tfc.temporal.experiments.activities import (
        _cleanup_native_execution_sync,
        _cleanup_running_cells_sync,
    )

    logger.warning("waiting_rerun_ends_lost_run", experiment_id=str(experiment.id))
    state = state_of(experiment)
    contexts = (state.get("workflow_args") or {}).get("native_runs") or {}
    if contexts:
        _cleanup_native_execution_sync(str(experiment.id), contexts, stopped=False)
    if state.get("state") == "pending":
        return  # Its own request, sent again, starts it: keep waiting.
    _cleanup_running_cells_sync(str(experiment.id), manage_connections=False)
    ExperimentsTable.no_workspace_objects.filter(
        id=experiment.id, status__in=_GOING
    ).update(status=StatusType.FAILED.value)


def _start(
    experiment_id,
    request,
    workspace_id,
    user_id,
    could_write,
    new_metric_ids,
    execution_key,
):
    """Start the rerun if nothing is going: (outcome, admission still to admit)."""
    from model_hub.services.experiment_submit import (
        ACTIVE_SUBSET_REFUSAL,
        BOUND_EXECUTION_REFUSAL,
        run_is_going,
        stage_rerun_batch,
        stage_subset_submission,
    )

    try:
        with transaction.atomic():
            experiment = _waiting_experiment(experiment_id, locked=True)
            if experiment is None:
                return DONE, None
            if run_is_going(experiment):
                return WAIT, None
            workspace = _authorized_workspace(workspace_id, user_id, could_write)
            if could_write and workspace is None:
                logger.warning(
                    "waiting_rerun_not_authorized", experiment_id=experiment_id
                )
                return DONE, None
            if request.get("full_rerun"):
                data = {"experiment_ids": [str(experiment.id)]}
                if request.get("max_concurrent_rows") is not None:
                    data["max_concurrent_rows"] = request["max_concurrent_rows"]
                admissions = stage_rerun_batch(
                    [experiment], data, workspace, execution_key=execution_key
                )
                return DONE, admissions[str(experiment.id)]
            if request.get("user_eval_metric_ids"):
                metric_ids = _metrics_to_score(experiment, request, new_metric_ids)
                if not metric_ids:
                    return DONE, None
                request = {**request, "user_eval_metric_ids": metric_ids}
            try:
                with transaction.atomic():
                    state = stage_subset_submission(
                        experiment, request, workspace, execution_key
                    )
            except (ValueError, ValidationError) as error:
                if str(error) in (ACTIVE_SUBSET_REFUSAL, BOUND_EXECUTION_REFUSAL):
                    return WAIT, None
                if not request.get("user_eval_metric_ids"):
                    raise
                # No bound run can record these scores (an evaluator without a
                # saved version): the classic rerun scores them.
                logger.info(
                    "waiting_rerun_scores_classic",
                    experiment_id=experiment_id,
                    error=str(error),
                )
                state = None
            if state is not None:
                return DONE, state["admission_id"]
            _start_classic(experiment, request, execution_key)
            return DONE, None
    except (ValueError, ValidationError) as error:
        # What it named is gone since: nothing is left to run.
        logger.warning(
            "waiting_rerun_refused", experiment_id=experiment_id, error=str(error)
        )
        return DONE, None


def _authorized_workspace(workspace_id, user_id, could_write):
    from accounts.models import User
    from accounts.models.workspace import Workspace

    workspace = (
        Workspace.no_workspace_objects.filter(id=workspace_id).first()
        if workspace_id
        else None
    )
    if workspace is None or not could_write:
        return workspace
    user = User.objects.filter(id=user_id, is_active=True).first()
    if user is None or not user.can_write_to_workspace(workspace):
        return None
    return workspace


def _metrics_to_score(experiment, request, new_metric_ids):
    """The evaluations the experiment still has, their columns set up."""
    from model_hub.views.experiment_runner import ExperimentRunner
    from model_hub.views.experiments import (
        _build_and_save_v2_column_order,
        _evals_without_columns,
    )

    kept = {
        str(metric_id)
        for metric_id in experiment.user_eval_template_ids.filter(
            id__in=request["user_eval_metric_ids"]
        ).values_list("id", flat=True)
    }
    metric_ids = [
        mid
        for mid in request["user_eval_metric_ids"]
        if mid in kept
        and not (mid in new_metric_ids and _scored_everywhere(experiment, mid))
    ]
    # A rerun of one output that ended meanwhile set up a new evaluation's
    # columns for that output only.
    to_set_up = [
        mid
        for mid in metric_ids
        if mid in new_metric_ids or _evals_without_columns(experiment, [mid])
    ]
    if to_set_up:
        runner = ExperimentRunner(experiment_id=experiment.id)
        runner.load_experiment()
        runner.empty_or_create_evals_column(eval_template_ids=to_set_up)
        experiment.user_eval_template_ids.filter(id__in=to_set_up).update(
            status=StatusType.EXPERIMENT_EVALUATION.value
        )
        _build_and_save_v2_column_order(experiment, experiment.snapshot_dataset)
    return metric_ids


def _scored_everywhere(experiment, metric_id):
    """Whether a run has scored every row of every output with this evaluation."""
    rows = Row.objects.filter(
        dataset_id=experiment.snapshot_dataset_id, deleted=False
    ).count()
    variant_ids = ExperimentDatasetTable.objects.filter(
        experiment=experiment, deleted=False
    ).values_list("id", flat=True)
    return bool(variant_ids) and all(
        Cell.objects.filter(
            dataset_id=experiment.snapshot_dataset_id,
            column__source_id__startswith=f"{variant_id}-",
            column__source_id__endswith=f"-sourceid-{metric_id}",
            column__source__in=[
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
            ],
            column__deleted=False,
            status__in=[CellStatus.PASS.value, CellStatus.ERROR.value],
        )
        .values("row_id")
        .distinct()
        .count()
        >= rows
        for variant_id in variant_ids
    )


def _start_classic(experiment, request, execution_key):
    """Evaluations of outputs no bound run recorded, in the classic rerun."""
    from model_hub.views.experiments import start_classic_eval_rerun
    from tfc.temporal.experiments.client import rerun_was_started

    metric_ids = request.get("user_eval_metric_ids")
    if not metric_ids:
        raise ValueError("The selected outputs are no longer part of this experiment.")
    rerun_id = str(uuid5(NAMESPACE_URL, execution_key))
    started = rerun_was_started(str(experiment.id), rerun_id)
    if started is None:
        raise WaitingRerunNotStarted("the workflow service did not answer")
    if started:
        return
    response = start_classic_eval_rerun(
        experiment, metric_ids, request, rerun_id=rerun_id
    )
    if response.status_code >= 500:
        raise WaitingRerunNotStarted(str(response.data))
    if response.status_code >= 400:
        raise ValueError(str(response.data))
