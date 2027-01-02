import time

import structlog
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from temporalio.exceptions import ApplicationError

from simulate.models import AgentOptimiserRun, TestExecution
from simulate.models.test_execution import EvalExplanationSummaryStatus
from simulate.services.scoring_status import summary_job_alive
from simulate.utils.agent_optimiser import (
    OPTIMISER_RUN_LATEST_START,
    OPTIMISER_RUN_QUEUE_WAIT_SECONDS,
    OPTIMISER_RUN_TIME_LIMIT_SECONDS,
    execute_simulation_analysis,
)
from simulate.utils.agent_prompt_optimiser import run_agent_prompt_optimiser
from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.drop_in.marks_failed import MarksFailedTaskWorkflow, failure_marker
from tfc.utils.error_codes import get_error_message
from tfc.utils.optimiser_errors import is_missing_prompt_opt
from tfc.utils.optimiser_limits import OptimiserSettingsError

logger = structlog.get_logger(__name__)

# How long the job waits for a summary job already on its way (the summary job's
# own limit; the job's time limit holds this much for the summary).
SUMMARY_WAIT_SECONDS = 1800
SUMMARY_POLL_SECONDS = 15
# The run's note of the summary claim its job is making inline: written before
# the claim and gone once the summary is made, so the job's marker can fail
# that summary if the job dies meanwhile.
SUMMARY_CLAIM_KEY = "summary_claimed_at"


def _current_summary(test_execution_id):
    """The test run's summary if it is current (completed), else None."""
    return (
        TestExecution.objects.filter(
            id=test_execution_id,
            eval_explanation_summary_status=EvalExplanationSummaryStatus.COMPLETED,
        )
        .values_list("eval_explanation_summary", flat=True)
        .first()
    )


def _with_run_summary(run: AgentOptimiserRun) -> dict:
    """The run's input, with the test run's current summary in it.

    The analysis reads the summary. Whether it is current is read here, when
    the job starts, never from what was queued: a current one is used as it
    is, and a missing or out-of-date one is made first, inside the job the
    person started, never inside a web request. When making it fails, the
    analysis gets no summary rather than the old one.
    """
    input_data = dict(run.input_data or {})
    input_data.pop(SUMMARY_CLAIM_KEY, None)
    test_execution_id = input_data.get("test_execution_id")
    if not test_execution_id:
        return input_data
    current = _current_summary(test_execution_id)
    if current is not None:
        input_data["cluster_dict_by_eval"] = current
        return input_data

    # Claimed as the refresh view claims it: while a summary job is alive
    # (the pane's Refresh, say), this job makes none and waits for that one.
    now = timezone.now()
    run.input_data = {**input_data, SUMMARY_CLAIM_KEY: now.isoformat()}
    run.save(update_fields=["input_data", "updated_at"])
    claimed = (
        TestExecution.objects.filter(id=test_execution_id)
        .exclude(summary_job_alive(now))
        .update(
            eval_explanation_summary_status=EvalExplanationSummaryStatus.RUNNING,
            eval_explanation_summary_last_updated=now,
        )
    )
    if not claimed:
        input_data["cluster_dict_by_eval"] = _summary_of_the_job_on_its_way(
            run, test_execution_id
        )
        run.input_data = input_data
        run.save(update_fields=["input_data", "updated_at"])
        return input_data

    from simulate.tasks.eval_summary_tasks import run_eval_summary_task

    logger.info(
        "optimiser_run_making_missing_summary",
        run_id=str(run.id),
        test_execution_id=str(test_execution_id),
    )
    run_eval_summary_task(str(test_execution_id), now.isoformat())
    made = (
        TestExecution.objects.filter(id=test_execution_id)
        .values_list("eval_explanation_summary", "eval_explanation_summary_status")
        .first()
    )
    summary, summary_status = made if made is not None else (None, None)
    if summary_status not in (
        EvalExplanationSummaryStatus.COMPLETED,
        # Made by this job; a verdict landed while it ran. Still the newest.
        EvalExplanationSummaryStatus.PENDING,
    ):
        # The remake failed: what is stored is the old summary, which is not
        # analysed as if it were current. The analysis runs without one.
        logger.warning(
            "optimiser_run_summary_not_made",
            run_id=str(run.id),
            test_execution_id=str(test_execution_id),
            summary_status=summary_status,
        )
        summary = None
    input_data["cluster_dict_by_eval"] = summary
    run.input_data = input_data
    run.save(update_fields=["input_data", "updated_at"])
    return input_data


def _summary_of_the_job_on_its_way(run: AgentOptimiserRun, test_execution_id):
    """Wait for the summary job already on its way, up to SUMMARY_WAIT_SECONDS,
    and take what it stored: current, or out of date because a verdict landed
    while it ran (still the newest). A job that failed, or is still running
    when the wait ends, leaves the analysis without a summary: a second one is
    not paid for."""
    deadline = time.monotonic() + SUMMARY_WAIT_SECONDS
    while (
        TestExecution.objects.filter(id=test_execution_id)
        .filter(summary_job_alive())
        .exists()
    ):
        if time.monotonic() >= deadline:
            logger.warning(
                "optimiser_run_summary_still_on_its_way",
                run_id=str(run.id),
                test_execution_id=str(test_execution_id),
            )
            return None
        time.sleep(SUMMARY_POLL_SECONDS)
    stored = (
        TestExecution.objects.filter(id=test_execution_id)
        .values_list("eval_explanation_summary", "eval_explanation_summary_status")
        .first()
    )
    summary, summary_status = stored if stored is not None else (None, None)
    if summary_status in (
        EvalExplanationSummaryStatus.COMPLETED,
        EvalExplanationSummaryStatus.PENDING,
    ):
        return summary
    logger.warning(
        "optimiser_run_summary_not_made",
        run_id=str(run.id),
        test_execution_id=str(test_execution_id),
        summary_status=summary_status,
    )
    return None


@temporal_activity(
    time_limit=OPTIMISER_RUN_TIME_LIMIT_SECONDS,
    max_retries=0,
    queue="tasks_l",
    schedule_to_start_timeout=OPTIMISER_RUN_QUEUE_WAIT_SECONDS,
    workflow_class=MarksFailedTaskWorkflow,
)
def execute_optimiser_run(run_id: str):
    """
    Execute a single agent optimiser run and save the results.

    Args:
        run_id: UUID of the AgentOptimiserRun

    Returns:
        dict: Result with status and data
    """

    run = AgentOptimiserRun.objects.get(id=run_id)

    # The job starts only while its run is pending: a run whose hand-off was
    # marked failed, or that a second delivery of this job already started,
    # starts nothing. One that would start so late it could outlive the run's
    # give-up marks it failed and starts nothing.
    now = timezone.now()
    pending = AgentOptimiserRun.objects.filter(
        id=run.id, status=AgentOptimiserRun.OptimiserStatus.PENDING
    )
    from simulate.selectors.debug_failures import calls_replaced_since

    execution_id = (run.input_data or {}).get("test_execution_id")
    if execution_id and calls_replaced_since(execution_id, run.created_at):
        pending.update(
            status=AgentOptimiserRun.OptimiserStatus.CANCELLED, updated_at=now
        )
        return {"status": "skipped", "run_id": str(run_id), "reason": "calls_replaced"}
    if now > run.created_at + OPTIMISER_RUN_LATEST_START:
        marked = pending.update(
            status=AgentOptimiserRun.OptimiserStatus.FAILED, updated_at=now
        )
        logger.warning(
            "optimiser_run_started_too_late",
            run_id=str(run_id),
            marked_failed=bool(marked),
        )
        return {"status": "skipped", "run_id": str(run_id), "reason": "too_late"}
    if not pending.update(
        status=AgentOptimiserRun.OptimiserStatus.RUNNING, updated_at=now
    ):
        logger.info("optimiser_run_not_pending", run_id=str(run_id))
        return {"status": "skipped", "run_id": str(run_id), "reason": "not_pending"}
    run.status = AgentOptimiserRun.OptimiserStatus.RUNNING
    # The job's own end is written only while the run is still running: once
    # its marker has failed it, a late end changes nothing.
    running = AgentOptimiserRun.objects.filter(
        id=run.id, status=AgentOptimiserRun.OptimiserStatus.RUNNING
    )

    try:
        logger.info(f"Executing optimiser run {run_id} for {run.agent_optimiser.name}")

        result = execute_simulation_analysis(_with_run_summary(run))
        completed = {
            "status": AgentOptimiserRun.OptimiserStatus.COMPLETED,
            "updated_at": timezone.now(),
        }
        if result:
            completed["result"] = result
        if not running.update(**completed):
            logger.warning(
                "optimiser_run_ended_after_it_was_failed", run_id=str(run_id)
            )

        logger.info(f"Optimiser run {run_id} completed successfully")

        return {
            "status": "success",
            "run_id": str(run_id),
            "result": result,
        }

    except Exception as e:
        failed = {
            "status": AgentOptimiserRun.OptimiserStatus.FAILED,
            "updated_at": timezone.now(),
        }
        if str(e):
            failed["metadata"] = {**(run.metadata or {}), "error": str(e)}
        running.update(**failed)
        logger.exception(f"Optimiser run {run_id} execution failed: {str(e)}")
        raise


@failure_marker("execute_optimiser_run")
def mark_optimiser_run_failed(run_id: str):
    """Mark failed a run whose job died without recording its end (never
    started, stopped heartbeating, or ran past its limit), and the summary it
    was making inline, if any.

    A run is failed only while pending or running; a run that ended, and a
    later press's summary, are left alone. Each is one conditional update, so
    a second run changes nothing.
    """
    input_data = (
        AgentOptimiserRun.objects.filter(id=run_id)
        .values_list("input_data", flat=True)
        .first()
    ) or {}
    marked = AgentOptimiserRun.objects.filter(
        id=run_id,
        status__in=(
            AgentOptimiserRun.OptimiserStatus.PENDING,
            AgentOptimiserRun.OptimiserStatus.RUNNING,
        ),
    ).update(status=AgentOptimiserRun.OptimiserStatus.FAILED, updated_at=timezone.now())
    claimed_at = parse_datetime(input_data.get(SUMMARY_CLAIM_KEY) or "")
    test_execution_id = input_data.get("test_execution_id")
    summary_marked = 0
    if claimed_at and test_execution_id:
        from simulate.tasks.eval_summary_tasks import fail_summary_claim

        summary_marked = fail_summary_claim(test_execution_id, claimed_at)
    logger.warning(
        "optimiser_run_job_died_marked_failed",
        run_id=str(run_id),
        marked_failed=bool(marked),
        summary_marked_failed=bool(summary_marked),
    )


@temporal_activity(time_limit=3600, queue="tasks_l")
def run_agent_prompt_optimiser_task(prompt_optimiser_run_id: str):
    """
    Temporal activity to run the agent prompt optimiser.
    """

    from simulate.utils.prompt_optimizer_scope import load_scoped_prompt_run

    prompt_optimiser_run = load_scoped_prompt_run(prompt_optimiser_run_id)
    prompt_optimiser_run.mark_as_running()

    try:
        run_agent_prompt_optimiser(prompt_optimiser_run_id)
    except OptimiserSettingsError as e:
        # Another attempt would read the same stored settings, so fail once.
        prompt_optimiser_run.mark_as_failed(error_message=str(e))
        raise ApplicationError(
            str(e), type="InvalidOptimiserSettings", non_retryable=True
        ) from e
    except ImportError as e:
        # Another attempt would not find the package either, so fail once.
        logger.exception(
            "agent_prompt_optimiser_import_failed", run_id=str(prompt_optimiser_run_id)
        )
        message = (
            str(e)
            if is_missing_prompt_opt(e)
            else get_error_message("FAILED_TO_OPTIMISE_PROMPT")
        )
        prompt_optimiser_run.mark_as_failed(error_message=message)
        raise ApplicationError(
            message, type="FeatureUnavailable", non_retryable=True
        ) from e
    except ValueError as e:
        prompt_optimiser_run.mark_as_failed(error_message=str(e))
    except Exception as e:
        logger.exception(
            f"Agent prompt optimiser task failed for run {prompt_optimiser_run_id}: {str(e)}"
        )
        prompt_optimiser_run.mark_as_failed(
            error_message=get_error_message("FAILED_TO_OPTIMISE_PROMPT")
        )

        raise
