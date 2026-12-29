"""SimulationRunnerWorkflow — hosted execution of the released SDK (plan §9).

Instead of the native per-call ``CallExecutionWorkflow``, this workflow hands a
``StartRunnerJob`` to the simulation-runner worker, which spawns the SDK as a
child process. Results flow back through the existing ALK ingestion API, so the
workflow only builds the job, supervises the child, and finalizes status.

All steps run on the ``simulation_runner`` queue.
"""

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import CancelledError, TimeoutType
from temporalio.exceptions import TimeoutError as ActivityTimeoutError

from simulate.temporal.constants import (
    HOSTED_RUNNER_CHAT_MODE,
    HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS,
    HOSTED_RUNNER_PARENT_SLACK_SECONDS,
    QUEUE_RUNNER,
)
from simulate.temporal.retry_policies import (
    DB_RETRY_POLICY,
    FINALIZE_DB_RETRY_POLICY,
    HOSTED_RUNNER_RETRY_POLICY,
    NO_RETRY_POLICY,
)
from simulate.temporal.types.hosted_runner import (
    AcquireRunnerSlotInput,
    AcquireRunnerSlotOutput,
    BuildRunnerJobInput,
    BuildRunnerJobOutput,
    FinalizeRunnerInput,
    ReleaseRunnerSlotInput,
    RunHostedJobInput,
    RunHostedJobOutput,
    SimulationRunnerInput,
    SimulationRunnerOutput,
)

DURABLE_FINALIZE_PATCH = "simulation-runner-durable-finalize"
RESUMABLE_RUNNER_PATCH = "simulation-runner-resumable-activity-v1"
FINALIZE_SCHEDULE_TO_CLOSE_TIMEOUT = timedelta(hours=1)


def _finalize_activity_kwargs(*, durable: bool) -> dict:
    kwargs: dict = {
        "start_to_close_timeout": timedelta(minutes=2),
        "retry_policy": FINALIZE_DB_RETRY_POLICY if durable else DB_RETRY_POLICY,
        "task_queue": QUEUE_RUNNER,
        "result_type": str,
    }
    if durable:
        kwargs["schedule_to_close_timeout"] = FINALIZE_SCHEDULE_TO_CLOSE_TIMEOUT
    return kwargs


def _failure_reason_from_outcome(outcome: RunHostedJobOutput) -> str | None:
    if outcome.phase == "timed_out":
        return "timed_out"
    if outcome.phase == "completed" and outcome.submission_status != "submitted":
        return "platform_error"
    return None


def _failure_reason_from_exception(exc: BaseException) -> str | None:
    cause = getattr(exc, "cause", None)
    if isinstance(cause, ActivityTimeoutError):
        if cause.type in (
            TimeoutType.START_TO_CLOSE,
            TimeoutType.SCHEDULE_TO_CLOSE,
        ):
            return "timed_out"
        return "platform_error"
    return None


@workflow.defn
class SimulationRunnerWorkflow:
    @workflow.run
    async def run(self, input: SimulationRunnerInput) -> SimulationRunnerOutput:
        admitted_job_id: str | None = None
        completed_outcome: RunHostedJobOutput | None = None
        use_durable_finalize = False
        try:
            job = await workflow.execute_activity(
                "build_runner_job",
                BuildRunnerJobInput(
                    test_execution_id=input.test_execution_id,
                    run_test_id=input.run_test_id,
                    scenario_ids=input.scenario_ids,
                    mode=input.mode,
                    simulator_id=input.simulator_id,
                    call_execution_ids=input.call_execution_ids,
                ),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=DB_RETRY_POLICY,
                task_queue=QUEUE_RUNNER,
                result_type=BuildRunnerJobOutput,
            )

            # D15: chat has no per-job child deadline to derive from (no voice
            # params), so it keeps its own fixed budget; every other mode's
            # timeout derives from the child's own run_seconds instead of a
            # shared parent cap.
            #
            # This workflow's command sequence must not depend on
            # run_seconds: an older worker's replayed history already has
            # run_hosted_sdk_job scheduled next, and code that emits any
            # other command here (a raise included) fails that replay
            # forever. Only the activity, which never replays, may refuse a
            # missing budget — so a missing/invalid value here just falls
            # back to a placeholder instead of branching the command out.
            if job.mode == HOSTED_RUNNER_CHAT_MODE:
                sdk_timeout = timedelta(seconds=HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS)
            elif isinstance(job.run_seconds, (int, float)) and job.run_seconds > 0:
                sdk_timeout = timedelta(
                    seconds=job.run_seconds + HOSTED_RUNNER_PARENT_SLACK_SECONDS
                )
            else:
                # The placeholder never becomes a real budget: the activity
                # fails the run with a typed error before it does anything
                # else, so this only needs to let that activity start.
                workflow.logger.warning(
                    f"run_hosted_sdk_job has no run_seconds budget for job "
                    f"{job.job_id}; using a placeholder parent timeout"
                )
                sdk_timeout = timedelta(seconds=HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS)

            use_slot_admission = workflow.patched("hosted-runner-slot-admission-v1")
            use_resumable_runner = workflow.patched(RESUMABLE_RUNNER_PATCH)
            runner_retry_policy = (
                HOSTED_RUNNER_RETRY_POLICY if use_resumable_runner else NO_RETRY_POLICY
            )
            if use_slot_admission:
                while True:
                    wait_seconds = 2
                    while True:
                        admission = await workflow.execute_activity(
                            "acquire_hosted_runner_slot",
                            AcquireRunnerSlotInput(
                                job_id=job.job_id,
                                org_id=input.org_id,
                                test_execution_id=input.test_execution_id,
                            ),
                            start_to_close_timeout=timedelta(seconds=30),
                            retry_policy=DB_RETRY_POLICY,
                            task_queue=QUEUE_RUNNER,
                            result_type=AcquireRunnerSlotOutput,
                        )
                        if admission.admitted:
                            admitted_job_id = job.job_id
                            break
                        await workflow.sleep(timedelta(seconds=wait_seconds))
                        wait_seconds = min(wait_seconds * 2, 15)

                    busy_backoff = 2
                    busy_attempts = 0
                    reacquire = False
                    while True:
                        outcome = await workflow.execute_activity(
                            "run_hosted_sdk_job",
                            RunHostedJobInput(
                                job_id=job.job_id,
                                run_id=job.run_id,
                                mode=job.mode,
                                job_json=job.job_json,
                                run_seconds=job.run_seconds,
                                org_id=input.org_id,
                                requeue_on_busy=True,
                                job_storage_key=job.job_storage_key,
                            ),
                            start_to_close_timeout=sdk_timeout,
                            heartbeat_timeout=timedelta(seconds=60),
                            retry_policy=runner_retry_policy,
                            task_queue=QUEUE_RUNNER,
                            result_type=RunHostedJobOutput,
                        )
                        if outcome.phase != "worker_busy":
                            admitted_job_id = None
                            break
                        busy_attempts += 1
                        await workflow.sleep(timedelta(seconds=busy_backoff))
                        busy_backoff = min(busy_backoff * 2, 15)
                        if busy_attempts % 3 == 0:
                            # Refresh the slot lease while bouncing to an idle worker.
                            refresh = await workflow.execute_activity(
                                "acquire_hosted_runner_slot",
                                AcquireRunnerSlotInput(
                                    job_id=job.job_id,
                                    org_id=input.org_id,
                                    test_execution_id=input.test_execution_id,
                                ),
                                start_to_close_timeout=timedelta(seconds=30),
                                retry_policy=DB_RETRY_POLICY,
                                task_queue=QUEUE_RUNNER,
                                result_type=AcquireRunnerSlotOutput,
                            )
                            if not refresh.admitted:
                                admitted_job_id = None
                                reacquire = True
                                break
                    if not reacquire:
                        break
            else:
                outcome = await workflow.execute_activity(
                    "run_hosted_sdk_job",
                    RunHostedJobInput(
                        job_id=job.job_id,
                        run_id=job.run_id,
                        mode=job.mode,
                        job_json=job.job_json,
                        run_seconds=job.run_seconds,
                        job_storage_key=job.job_storage_key,
                    ),
                    start_to_close_timeout=sdk_timeout,
                    heartbeat_timeout=timedelta(seconds=60),
                    retry_policy=runner_retry_policy,
                    task_queue=QUEUE_RUNNER,
                    result_type=RunHostedJobOutput,
                )

            # A completed simulation whose results never landed is NOT a pass —
            # gate on the submission too, and drive finalize off the derived
            # phase so a failed upload doesn't roll up to a zero-call COMPLETED.
            completed = (
                outcome.phase == "completed"
                and outcome.submission_status == "submitted"
            )
            if completed:
                completed_outcome = outcome
            finalize_phase = "completed" if completed else "failed"
            status_reason = None if completed else _failure_reason_from_outcome(outcome)
            use_durable_finalize = workflow.patched(DURABLE_FINALIZE_PATCH)

            await workflow.execute_activity(
                "finalize_hosted_execution",
                FinalizeRunnerInput(
                    test_execution_id=input.test_execution_id,
                    job_phase=finalize_phase,
                    status_reason=status_reason,
                ),
                **_finalize_activity_kwargs(durable=use_durable_finalize),
            )

            return SimulationRunnerOutput(
                status="COMPLETED" if completed else "FAILED",
                job_phase=outcome.phase,
                submission_status=outcome.submission_status,
                report_hash=outcome.report_hash,
                error=None if completed else outcome.detail,
            )
        except (CancelledError, asyncio.CancelledError):
            if admitted_job_id is not None:
                try:
                    await workflow.execute_activity(
                        "release_hosted_runner_slot",
                        ReleaseRunnerSlotInput(
                            job_id=admitted_job_id, org_id=input.org_id
                        ),
                        start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=DB_RETRY_POLICY,
                        task_queue=QUEUE_RUNNER,
                    )
                except Exception:  # noqa: BLE001
                    workflow.logger.warning(
                        "Failed to release hosted runner slot", exc_info=True
                    )
                admitted_job_id = None
            use_durable_finalize = workflow.patched(DURABLE_FINALIZE_PATCH)
            await workflow.execute_activity(
                "finalize_hosted_execution",
                FinalizeRunnerInput(
                    test_execution_id=input.test_execution_id,
                    job_phase="cancelled",
                ),
                **_finalize_activity_kwargs(durable=use_durable_finalize),
            )
            return SimulationRunnerOutput(status="CANCELLED", error="cancelled")
        except Exception as exc:  # noqa: BLE001
            if admitted_job_id is not None:
                try:
                    await workflow.execute_activity(
                        "release_hosted_runner_slot",
                        ReleaseRunnerSlotInput(
                            job_id=admitted_job_id, org_id=input.org_id
                        ),
                        start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=DB_RETRY_POLICY,
                        task_queue=QUEUE_RUNNER,
                    )
                except Exception:  # noqa: BLE001
                    workflow.logger.warning(
                        "Failed to release hosted runner slot", exc_info=True
                    )
                admitted_job_id = None
            # Cancelling a running activity is surfaced by Temporal as an
            # ActivityError whose cause is CancelledError, not always as a
            # bare workflow CancelledError.
            use_durable_finalize = workflow.patched(DURABLE_FINALIZE_PATCH)
            if isinstance(getattr(exc, "cause", None), CancelledError):
                await workflow.execute_activity(
                    "finalize_hosted_execution",
                    FinalizeRunnerInput(
                        test_execution_id=input.test_execution_id,
                        job_phase="cancelled",
                    ),
                    **_finalize_activity_kwargs(durable=use_durable_finalize),
                )
                return SimulationRunnerOutput(status="CANCELLED", error="cancelled")
            if use_durable_finalize and completed_outcome is not None:
                # The child run already completed and submitted its results;
                # never downgrade it to failed if only finalize errored.
                workflow.logger.error(
                    "SimulationRunnerWorkflow finalize failed after "
                    f"completed run: {exc}"
                )
                return SimulationRunnerOutput(
                    status="COMPLETED",
                    job_phase=completed_outcome.phase,
                    submission_status=completed_outcome.submission_status,
                    report_hash=completed_outcome.report_hash,
                    error=str(exc),
                )
            workflow.logger.error(f"SimulationRunnerWorkflow failed: {exc}")
            try:
                await workflow.execute_activity(
                    "finalize_hosted_execution",
                    FinalizeRunnerInput(
                        test_execution_id=input.test_execution_id,
                        job_phase="failed",
                        status_reason=_failure_reason_from_exception(exc),
                    ),
                    **_finalize_activity_kwargs(durable=use_durable_finalize),
                )
            except Exception:  # noqa: BLE001
                pass
            return SimulationRunnerOutput(status="FAILED", error=str(exc))
