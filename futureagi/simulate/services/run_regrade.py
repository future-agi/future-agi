"""Grade a finished run's calls again with chosen evals, without rerunning them.

The run-test page's ``run-new-evals`` and the environments API's
``runs/{id}/evaluations/run`` both go through here, so the two can never
disagree about what is refused, what is marked and what is dispatched. Each
caller keeps its own request parsing and words its own answers; this module
raises a typed exception for every refusal.
"""

import uuid
from dataclasses import dataclass, field
from typing import Any

import structlog
from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from simulate.models import (
    CallExecution,
    HostedHarnessJob,
    RunTest,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.services.eval_result_store import (
    keep_replaced_verdicts,
    replaced_verdict_rows,
)
from simulate.services.harness_evals import regrade_mapping, require_recording_if_mapped
from simulate.services.harness_run_evals import (
    EVAL_QUEUED_KEY,
    assert_run_credit_budget_available,
    stamp_eval_queued,
)
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
    estimate_regrade_credits,
    eval_config_grading_hash,
    merge_grading_snapshot,
)
from simulate.services.test_executor import run_new_evals_on_call_executions_task
from simulate.utils.verdicts import pending_placeholder

logger = structlog.get_logger(__name__)

# What a slot held before its placeholder when it held nothing.
NO_OUTPUT = object()


@dataclass
class Pended:
    """The calls set pending, and what each held before, for a put-back."""

    calls: list = field(default_factory=list)
    previous_outputs: dict[Any, dict[str, Any]] = field(default_factory=dict)
    previous_eval_completed: dict[Any, Any] = field(default_factory=dict)
    previous_eval_queued: dict[Any, Any] = field(default_factory=dict)
    replacement_id: uuid.UUID = field(default_factory=uuid.uuid4)


def pend_evals(
    call_execution_ids,
    eval_configs,
    *,
    organization_id,
    workspace_id,
    replaced_by=None,
    definitions=None,
) -> Pended:
    """Set each call's slot for these evals pending, keeping what it replaces.

    The one place a placeholder goes over a verdict to grade it again. The
    calls are locked and read under the lock, so a verdict a grader stored
    since the caller looked is kept, never written over. Each verdict a
    placeholder replaces is kept in ``SimulateEvalResult`` in the same
    transaction; ``definitions`` overrides the definition read from a config,
    for a caller that edited the config first. Call inside a transaction.
    """
    pended = Pended()
    configs_by_key = {str(config.id): config for config in eval_configs}
    keys = list(configs_by_key)
    stamped_at = timezone.now()
    replaced_rows = []
    for call_execution in (
        CallExecution.objects.select_for_update()
        .filter(id__in=list(call_execution_ids))
        .order_by("id")
    ):
        # Provider-agnostic eval flags live in call_metadata
        call_execution.call_metadata = call_execution.call_metadata or {}
        pended.previous_eval_completed[call_execution.id] = (
            call_execution.call_metadata.get("eval_completed", NO_OUTPUT)
        )
        pended.previous_eval_queued[call_execution.id] = (
            call_execution.call_metadata.get(EVAL_QUEUED_KEY, NO_OUTPUT)
        )
        call_execution.call_metadata["eval_started"] = True
        call_execution.call_metadata["eval_completed"] = False
        # The placeholders' scoring clock starts at this dispatch, not at the
        # call's own, possibly old, completion.
        stamp_eval_queued(call_execution.call_metadata, keys, now=stamped_at)
        call_execution.eval_outputs = call_execution.eval_outputs or {}
        previous = {
            key: call_execution.eval_outputs.get(key, NO_OUTPUT) for key in keys
        }
        pended.previous_outputs[call_execution.id] = previous
        replaced_rows.extend(
            replaced_verdict_rows(
                call_execution=call_execution,
                slots={
                    key: slot for key, slot in previous.items() if slot is not NO_OUTPUT
                },
                eval_configs=configs_by_key,
                organization_id=organization_id,
                workspace_id=workspace_id,
                replacement_id=pended.replacement_id,
                replaced_at=stamped_at,
                replaced_by=replaced_by,
                definitions=definitions,
            )
        )
        # A harness result is held in its placeholder, so a regrade that ends
        # without a verdict of its own puts it back.
        for key in keys:
            call_execution.eval_outputs[key] = pending_placeholder(
                call_execution.eval_outputs.get(key)
            )
        pended.calls.append(call_execution)
    if pended.calls:
        CallExecution.objects.bulk_update(
            pended.calls, ["call_metadata", "eval_outputs"]
        )
    keep_replaced_verdicts(replaced_rows)
    return pended


class RegradeStillFinishing(Exception):
    """A harness job that ran one of these runs has not ended yet."""

    def __init__(self):
        super().__init__("This run is still finishing. Try again in a moment.")


class RegradeEvalNotFound(Exception):
    """An eval config asked for is missing or belongs to another run test.

    Nothing was written.
    """


class RegradeRefused(Exception):
    """An eval the platform can't grade was asked for. Nothing was written."""


NO_COMPLETED_CALL_MESSAGE = "Nothing to grade again: no call in this run completed."


class RegradeRunNotCompleted(Exception):
    """The run is not COMPLETED, so evaluations cannot be re-run on it."""

    def __init__(self, status_value):
        super().__init__(
            "Evals can be re-run only on a run that completed. "
            f"This run is {status_value}."
        )
        self.status = status_value


class RegradeNoCalls(Exception):
    """The chosen runs have no calls to grade. Nothing was written."""


class RegradeNoCompletedCall(Exception):
    """A chosen run has no completed call. Nothing was written.

    The graders skip every call that did not complete, and a run leaves
    EVALUATING only once a completed call of it has been graded, so such a
    run would stay EVALUATING for good.
    """


class RegradeAlreadyRunning(Exception):
    """Another request moved one of the runs to EVALUATING first.

    Nothing this request would have written was kept.
    """

    def __init__(self):
        super().__init__("Grading is already running on this run.")


class RegradeDispatchFailed(Exception):
    """The grading job could not be queued.

    Raised after every call's previous outputs and every run's previous
    status were put back; the markers that say the dispatch failed stay.
    """

    def __init__(self, call_execution_count):
        super().__init__("The grading job could not be queued.")
        self.call_execution_count = call_execution_count


def regrade_still_finishing(execution_ids, *, harness_run):
    """Raise ``RegradeStillFinishing`` while a harness job of these runs is live.

    The execution turns COMPLETED at the last call's ingest, but teardown
    later writes the job's end state onto it, which would overwrite
    EVALUATING mid-grade. Teardown commits the job and the run together, so
    callers ask this before they read the runs' status: that read then sees
    whatever teardown wrote.
    """
    if (
        harness_run
        and HostedHarnessJob.no_workspace_objects.filter(
            test_execution__in=execution_ids
        )
        .exclude(
            state__in=(
                HostedHarnessJob.State.COMPLETED,
                HostedHarnessJob.State.FAILED,
                HostedHarnessJob.State.CANCELED,
            )
        )
        .exists()
    ):
        raise RegradeStillFinishing()


def preflight_harness_regrade(
    test_execution: TestExecution,
    *,
    evals_per_call: int = 0,
    organization_id: Any = None,
) -> None:
    """Run read-only readiness checks for re-grading one harness run.

    Called before an edit is saved so a refusal writes nothing. Checks the
    harness job first because teardown commits the job and run together,
    ensuring the status read immediately after reflects teardown's final state.

    With ``evals_per_call`` set, also checks the run's credit headroom the way
    ``regrade_run_evals`` does (``HostedHarnessError`` 409
    ``run_limit_reached``), so a run at its credit limit refuses before the
    edit is saved instead of after.
    """
    regrade_still_finishing([str(test_execution.id)], harness_run=True)

    # Read after the job check, for the teardown reason it gives.
    test_execution.refresh_from_db(fields=["status", "execution_metadata"])
    if test_execution.status != TestExecution.ExecutionStatus.COMPLETED:
        raise RegradeRunNotCompleted(test_execution.status)

    completed_calls = CallExecution.objects.filter(
        test_execution=test_execution,
        status=CallExecution.CallStatus.COMPLETED,
    ).count()
    if not completed_calls:
        raise RegradeNoCompletedCall(NO_COMPLETED_CALL_MESSAGE)

    if evals_per_call > 0:
        assert_run_credit_budget_available(
            test_execution,
            test_execution,
            queued_eval_units=completed_calls * evals_per_call,
            organization_id=organization_id,
        )


def regrade_drift_for_execution(
    execution: TestExecution,
    *,
    live_evals: Any | None = None,
) -> dict[str, Any] | None:
    """Return re-gradable eval drift or a post-run tool-call flip, or ``None``.

    Compares each live re-gradable eval's grading-field content hash against the
    run's stored ``grading_snapshot`` in ``execution_metadata`` (never
    ``updated_at``, which fires on renames), plus whether
    ``enable_tool_evaluation`` was turned ON since this run was graded.

    Strictly gated on ``regrade_mapping(c) is not None`` so harness-only
    ``sub_goals.json`` evals never show a dead re-grade CTA.
    """
    if execution.status != TestExecution.ExecutionStatus.COMPLETED:
        return None
    job = getattr(execution, "hosted_harness_job", None)
    if job is not None:
        if job.fix_run_id is not None:
            return None
        if job.state not in (
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        ):
            return None
    metadata = execution.execution_metadata
    snapshot = (
        metadata.get(GRADING_SNAPSHOT_KEY) if isinstance(metadata, dict) else None
    )
    if not isinstance(snapshot, dict):
        return None

    snap_hashes = snapshot.get("eval_hashes")
    snap_hashes = snap_hashes if isinstance(snap_hashes, dict) else {}
    snap_tool = snapshot.get("enable_tool_evaluation")

    if live_evals is not None:
        configs = [live.config for live in live_evals.values()]
    else:
        configs = list(
            SimulateEvalConfig.objects.filter(
                run_test_id=execution.run_test_id, deleted=False
            ).select_related("eval_template")
        )

    changed_configs: list[SimulateEvalConfig] = []
    for cfg in configs:
        if regrade_mapping(cfg) is None:
            continue
        stored_hash = snap_hashes.get(str(cfg.id))
        if stored_hash is None:
            continue
        if stored_hash != eval_config_grading_hash(cfg):
            changed_configs.append(cfg)

    changed_configs.sort(
        key=lambda cfg: (str(cfg.name or cfg.eval_template.name or ""), str(cfg.id))
    )
    tool_evaluation_added = (
        snap_tool is False and bool(execution.run_test.enable_tool_evaluation) is True
    )
    if not changed_configs and not tool_evaluation_added:
        return None

    counts = CallExecution.objects.filter(
        test_execution_id=execution.id,
        status=CallExecution.CallStatus.COMPLETED,
        deleted=False,
    ).aggregate(
        completed_calls=Count("id"),
        scenario_count=Count("scenario_id", distinct=True),
    )
    completed_calls = int(counts.get("completed_calls") or 0)
    if completed_calls <= 0:
        return None

    return {
        "changed_evals": [
            {
                "id": str(cfg.id),
                "name": str(cfg.name or cfg.eval_template.name or "Evaluation"),
            }
            for cfg in changed_configs
        ],
        "tool_evaluation_added": tool_evaluation_added,
        "regrade_call_count": completed_calls,
        "scenario_count": int(counts.get("scenario_count") or 0),
        "estimated_credits": estimate_regrade_credits(
            changed_configs,
            completed_calls,
            include_tool_evaluation=tool_evaluation_added,
        ),
    }


def regrade_run_evals(
    run_test,
    execution_ids,
    previous_test_execution_statuses,
    eval_config_ids,
    *,
    harness_run,
    enable_tool_evaluation=None,
    replaced_by=None,
    artifact_level=None,
    definitions=None,
):
    """Mark the runs evaluating and queue one grading job for all their calls.

    ``execution_ids`` are finished runs of ``run_test`` and
    ``previous_test_execution_statuses`` their statuses as the caller read
    them; the caller has checked both. ``eval_config_ids`` are checked here,
    so neither caller can queue the grader with another run test's config.
    Every refusal leaves the database as it was. Returns how many calls
    were queued.

    Each verdict a placeholder replaces is kept in ``SimulateEvalResult`` as the
    run's own score, replaced, with the time and ``replaced_by`` (the person
    who asked, when there is one). It is written in the same transaction as
    the placeholder, so the original can't be lost between the two.
    """
    # The grader loads these ids without a run-test scope, so the scope is
    # enforced here, where both callers share it.
    if (
        not eval_config_ids
        and enable_tool_evaluation is not True
        and not run_test.enable_tool_evaluation
    ):
        raise RegradeRefused(
            "Select at least one evaluation or enable tool-call evaluation to grade again."
        )
    eval_configs = list(
        SimulateEvalConfig.objects.filter(
            id__in=eval_config_ids, run_test=run_test
        ).select_related("eval_template")
    )
    if len(eval_configs) != len(eval_config_ids):
        raise RegradeEvalNotFound()

    # On a harness run, a result column the platform can't grade
    # would be marked pending and never scored, so the whole request
    # is refused before anything is written. The grader works out a
    # harness suite eval's inputs itself, so its config keeps its
    # empty mapping and later harness runs treat it exactly as before.
    if harness_run:
        for eval_config in eval_configs:
            mapping = regrade_mapping(eval_config)
            name = eval_config.name or "This evaluation"
            if mapping is None:
                raise RegradeRefused(
                    f"{name} is scored by the harness during the call. Only rerunning "
                    "the call refreshes it."
                )
            require_recording_if_mapped(name, mapping, artifact_level)

    if not CallExecution.objects.filter(test_execution_id__in=execution_ids).exists():
        raise RegradeNoCalls()

    # Only completed calls are graded again, as the first grading did, so a
    # failed or cancelled call is neither billed nor counted in pass rates.
    # Bulk-fetch the ids in a single query rather than one per run (N+1).
    call_execution_ids = [
        str(ce_id)
        for ce_id in CallExecution.objects.filter(
            test_execution_id__in=execution_ids,
            status=CallExecution.CallStatus.COMPLETED,
        )
        .values_list("id", flat=True)
        .iterator(chunk_size=1000)
    ]

    # A run returns to COMPLETED only once a completed call of it has
    # been graded, so a run with none would stay EVALUATING for good.
    completed_calls_by_exec = {
        str(execution_id): call_count
        for execution_id, call_count in CallExecution.objects.filter(
            test_execution_id__in=execution_ids,
            status=CallExecution.CallStatus.COMPLETED,
        )
        .values("test_execution_id")
        .annotate(call_count=Count("id"))
        .values_list("test_execution_id", "call_count")
    }
    executions_with_a_completed_call = set(completed_calls_by_exec)
    without_a_completed_call = [
        execution_id
        for execution_id in execution_ids
        if execution_id not in executions_with_a_completed_call
    ]
    if without_a_completed_call:
        if len(execution_ids) == 1:
            raise RegradeNoCompletedCall(NO_COMPLETED_CALL_MESSAGE)
        missing = len(without_a_completed_call)
        shown = ", ".join(without_a_completed_call[:3])
        if missing > 3:
            shown += ", ..."
        raise RegradeNoCompletedCall(
            f"{missing} of the {len(execution_ids)} selected runs "
            f"{'has' if missing == 1 else 'have'} no completed call: {shown}."
        )

    # The claim, the column order and the placeholders commit together,
    # so a failure part way leaves the run COMPLETED as it was, and the
    # graders are dispatched only after the commit. The claim is
    # conditional, so two requests racing past the status check above
    # can't both dispatch graders: the second moves nothing and stops.
    with transaction.atomic():
        claimed = TestExecution.objects.filter(
            id__in=execution_ids,
            status=TestExecution.ExecutionStatus.COMPLETED,
        ).update(
            status=TestExecution.ExecutionStatus.EVALUATING,
            picked_up_by_executor=False,
        )
        if claimed != len(execution_ids):
            # Raising out of ``atomic`` rolls the partial claim back.
            raise RegradeAlreadyRunning()

        # Update run_test.enable_tool_evaluation if provided
        previous_enable_tool_evaluation = run_test.enable_tool_evaluation
        if enable_tool_evaluation is not None:
            run_test.enable_tool_evaluation = enable_tool_evaluation
            run_test.save(update_fields=["enable_tool_evaluation"])
            logger.info(
                f"Updated enable_tool_evaluation to {enable_tool_evaluation} for run test {run_test.id}"
            )

        # Update each test execution's column order in memory-bounded, locked
        # batches so concurrent writers cannot drop sibling metadata keys.
        BATCH_SIZE = 100
        test_execution_count = 0
        updated_test_executions = []
        no_snapshot = object()
        previous_grading_snapshots = {}
        fallback_snapshot = None

        # Precompute the eval-config columns once; they are identical
        # for every test_execution so recomputing inside the loop is
        # pure overhead.
        eval_column_entries = [
            {
                "column_name": eval_config.name,
                "id": str(eval_config.id),
                "eval_config": eval_config.eval_template.config,
                "visible": True,
                "type": "evaluation",
            }
            for eval_config in eval_configs
        ]

        effective_tool_eval = (
            bool(enable_tool_evaluation)
            if enable_tool_evaluation is not None
            else bool(run_test.enable_tool_evaluation)
        )
        evals_per_call = len(eval_configs) + (1 if effective_tool_eval else 0)

        ordered_execution_ids = sorted(dict.fromkeys(execution_ids), key=str)
        for offset in range(0, len(ordered_execution_ids), BATCH_SIZE):
            batch_ids = ordered_execution_ids[offset : offset + BATCH_SIZE]
            batch = list(
                TestExecution.all_objects.select_for_update()
                .filter(id__in=batch_ids)
                .only(
                    "id", "run_test_id", "execution_metadata", "picked_up_by_executor"
                )
                .order_by("id")
            )
            for test_execution in batch:
                exec_completed_calls = completed_calls_by_exec.get(
                    str(test_execution.id), 0
                )
                assert_run_credit_budget_available(
                    test_execution,
                    test_execution,
                    queued_eval_units=exec_completed_calls * evals_per_call,
                    organization_id=run_test.organization_id,
                )
                test_execution_count += 1

                # Re-read the locked row's metadata and merge only our keys so
                # sibling stamps (such as result_sink) stay intact.
                stored = test_execution.execution_metadata
                metadata: dict[str, Any] = (
                    dict(stored) if isinstance(stored, dict) else {}
                )
                metadata.pop("eval_dispatch_failed", None)

                raw_order = metadata.get("column_order")
                column_order = (
                    [dict(col) if isinstance(col, dict) else col for col in raw_order]
                    if isinstance(raw_order, list)
                    else []
                )

                # Normalize legacy camelCase keys in stored column_order entries.
                for _col in column_order:
                    if (
                        isinstance(_col, dict)
                        and "columnName" in _col
                        and "column_name" not in _col
                    ):
                        _col["column_name"] = _col.pop("columnName")

                # Get existing eval config IDs in column order
                existing_eval_ids = {
                    col.get("id")
                    for col in column_order
                    if isinstance(col, dict) and col.get("type") == "evaluation"
                }

                # Add new eval configs to column order if they don't exist
                for entry in eval_column_entries:
                    if entry["id"] not in existing_eval_ids:
                        column_order.append(dict(entry))
                        logger.info(
                            f"Added eval config {entry['column_name']} to column order "
                            f"for test execution {test_execution.id}"
                        )

                metadata["column_order"] = column_order
                # Keep the run's graded snapshot aligned with what this re-grade
                # actually queues so the "Test repaired" banner clears once queued
                # (and restores on dispatch failure below).
                existing_snapshot = metadata.get(GRADING_SNAPSHOT_KEY, no_snapshot)
                previous_grading_snapshots[str(test_execution.id)] = existing_snapshot
                if (
                    existing_snapshot is not no_snapshot
                    or eval_configs
                    or run_test.enable_tool_evaluation
                ):
                    if existing_snapshot is no_snapshot:
                        if fallback_snapshot is None:
                            fallback_snapshot = build_grading_snapshot(run_test)
                        base_snapshot = fallback_snapshot
                    else:
                        base_snapshot = existing_snapshot
                    metadata[GRADING_SNAPSHOT_KEY] = merge_grading_snapshot(
                        base_snapshot,
                        eval_configs,
                        enable_tool_evaluation=bool(run_test.enable_tool_evaluation),
                    )
                metadata["evals_updated_at"] = timezone.now().isoformat()
                test_execution.execution_metadata = metadata
                test_execution.picked_up_by_executor = False
                updated_test_executions.append(str(test_execution.id))

            if batch:
                TestExecution.all_objects.bulk_update(
                    batch,
                    [
                        "execution_metadata",
                        "picked_up_by_executor",
                    ],
                )

        # Convert eval_config_ids to strings
        eval_config_ids_str = [str(ec_id) for ec_id in eval_config_ids]

        # Every call's slots go pending, each verdict they replace kept, in
        # this transaction. What each held before is kept for a put-back.
        pended = pend_evals(
            call_execution_ids,
            eval_configs,
            organization_id=run_test.organization_id,
            workspace_id=run_test.workspace_id,
            replaced_by=replaced_by,
            definitions=definitions,
        )
        logger.info(
            f"Bulk updated eval_started flag and initialized eval_outputs for "
            f"{len(pended.calls)} call executions with {len(eval_configs)} eval configs"
        )

    # Trigger the async task to run evaluations. If the async backend is
    # unavailable, put every call and run back and let the caller say so.
    try:
        task = run_new_evals_on_call_executions_task.apply_async(
            args=(call_execution_ids, eval_config_ids_str)
        )
        logger.info(
            f"Triggered new evaluations task {task.id} for {len(call_execution_ids)} call executions "
            f"across {test_execution_count} test executions with {len(eval_config_ids)} eval configs. "
            f"Updated {len(updated_test_executions)} test executions to EVALUATING status. "
            f"Individual tasks will be spawned for parallel processing."
        )
    except Exception as dispatch_error:
        for call_execution in pended.calls:
            call_execution.call_metadata = call_execution.call_metadata or {}
            call_execution.call_metadata["eval_started"] = False
            call_execution.call_metadata["eval_dispatch_failed"] = str(dispatch_error)
            eval_completed = pended.previous_eval_completed[call_execution.id]
            if eval_completed is NO_OUTPUT:
                call_execution.call_metadata.pop("eval_completed", None)
            else:
                call_execution.call_metadata["eval_completed"] = eval_completed
            eval_queued = pended.previous_eval_queued[call_execution.id]
            if eval_queued is NO_OUTPUT:
                call_execution.call_metadata.pop(EVAL_QUEUED_KEY, None)
            else:
                call_execution.call_metadata[EVAL_QUEUED_KEY] = eval_queued
            for config_id, previous in pended.previous_outputs[
                call_execution.id
            ].items():
                if previous is NO_OUTPUT:
                    call_execution.eval_outputs.pop(config_id, None)
                else:
                    call_execution.eval_outputs[config_id] = previous
        # The verdicts go back on their calls. This request's kept copies stay:
        # the job may have reached its runner before the error came back, and
        # would then grade the slots again.
        if pended.calls:
            CallExecution.objects.bulk_update(
                pended.calls, ["call_metadata", "eval_outputs"]
            )
        ordered_failed_ids = sorted(updated_test_executions)
        if ordered_failed_ids:
            with transaction.atomic():
                for offset in range(0, len(ordered_failed_ids), BATCH_SIZE):
                    batch_ids = ordered_failed_ids[offset : offset + BATCH_SIZE]
                    failed_test_executions = list(
                        TestExecution.all_objects.select_for_update()
                        .filter(id__in=batch_ids)
                        .only(
                            "id",
                            "status",
                            "picked_up_by_executor",
                            "execution_metadata",
                        )
                        .order_by("id")
                    )
                    for test_execution in failed_test_executions:
                        test_execution.status = previous_test_execution_statuses.get(
                            str(test_execution.id), test_execution.status
                        )
                        test_execution.picked_up_by_executor = False
                        stored = test_execution.execution_metadata
                        metadata = dict(stored) if isinstance(stored, dict) else {}
                        prev_snapshot = previous_grading_snapshots.get(
                            str(test_execution.id), no_snapshot
                        )
                        if prev_snapshot is no_snapshot:
                            metadata.pop(GRADING_SNAPSHOT_KEY, None)
                        else:
                            metadata[GRADING_SNAPSHOT_KEY] = prev_snapshot
                        metadata["eval_dispatch_failed"] = str(dispatch_error)
                        test_execution.execution_metadata = metadata
                    if failed_test_executions:
                        TestExecution.all_objects.bulk_update(
                            failed_test_executions,
                            ["status", "picked_up_by_executor", "execution_metadata"],
                        )
        if (
            not eval_config_ids
            and enable_tool_evaluation is not None
            and enable_tool_evaluation != previous_enable_tool_evaluation
        ):
            RunTest.objects.filter(
                id=run_test.id,
                enable_tool_evaluation=enable_tool_evaluation,
            ).update(enable_tool_evaluation=previous_enable_tool_evaluation)
            run_test.enable_tool_evaluation = previous_enable_tool_evaluation
        logger.exception(
            "run_new_evals_dispatch_failed",
            run_test_id=str(run_test.id),
            call_execution_count=len(call_execution_ids),
            eval_config_count=len(eval_config_ids),
            error=str(dispatch_error),
        )
        raise RegradeDispatchFailed(len(call_execution_ids)) from dispatch_error

    return len(call_execution_ids)
