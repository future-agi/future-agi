from datetime import datetime, timedelta

import structlog
from django.contrib.postgres.aggregates import StringAgg
from django.db.models import CharField, F, Func, TextField, Value
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.models import CallExecution, SimulateEvalConfig, TestExecution
from simulate.models.test_execution import EvalExplanationSummaryStatus
from simulate.services.scoring_status import SUMMARY_JOB_GIVE_UP
from simulate.utils.eval_explaination_summary import _get_cluster_dict_by_eval
from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.drop_in.marks_failed import MarksFailedTaskWorkflow, failure_marker

logger = structlog.get_logger(__name__)

Summary = EvalExplanationSummaryStatus


# How long a summary job may wait in the queue. It then starts, and ends, well
# inside SUMMARY_JOB_GIVE_UP from its press; one that would start later never
# starts, so a second press after the give-up pays for the only job.
SUMMARY_QUEUE_WAIT_SECONDS = 1800
# How long a summary job may run.
SUMMARY_TIME_LIMIT_SECONDS = 1800
# A started job's stamp: its press's, one microsecond on. A second delivery no
# longer finds the press's stamp, the marker finds the row by equality, and the
# readers' give-up still counts from the press.
STARTED = timedelta(microseconds=1)
# The latest a job may start after its press: later, it could still be running
# when the page reads it as lost (SUMMARY_JOB_GIVE_UP) and lets a person press
# again, so it makes nothing.
SUMMARY_LATEST_START = SUMMARY_JOB_GIVE_UP - timedelta(
    seconds=SUMMARY_TIME_LIMIT_SECONDS
)


def _md5_of(*fields):
    """md5, in the database, of the rows' fields in id order: the rows are
    never read into the job. A row is written whole (``ROW(...)::text``), so
    a NULL field still counts, and hashed on its own first, so the joined text
    is a fixed size per row."""
    row = Func(
        Cast(Func(*(F(f) for f in fields), function="ROW"), TextField()),
        function="md5",
        output_field=TextField(),
    )
    return Func(
        Coalesce(StringAgg(row, delimiter=",", ordering="id"), Value("")),
        function="md5",
        output_field=CharField(),
    )


def _grading_digest(test_execution):
    """A digest of the grading the summary reads: the run's calls with their
    status and verdicts, and its eval configs. When it changes while the job
    runs, the summary was made without the change."""
    calls = CallExecution.objects.filter(test_execution_id=test_execution.id).aggregate(
        digest=_md5_of("id", "status", "eval_outputs")
    )["digest"]
    configs = SimulateEvalConfig.objects.filter(
        run_test_id=test_execution.run_test_id, deleted=False
    ).aggregate(digest=_md5_of("id"))["digest"]
    return f"{calls}:{configs}"


@temporal_activity(
    time_limit=SUMMARY_TIME_LIMIT_SECONDS,
    max_retries=0,
    queue="tasks_l",
    schedule_to_start_timeout=SUMMARY_QUEUE_WAIT_SECONDS,
    workflow_class=MarksFailedTaskWorkflow,
)
def run_eval_summary_task(test_execution_id, asked_at=None):
    """Make and store a run's evaluation explanation summary, for the press
    stamped ``asked_at`` (an ISO time).

    The job starts only while its press stands: the run still running with
    that stamp. A job whose press was undone, given up or taken over by a later
    press, or that arrives a second time, makes nothing and writes nothing. A
    job that names no press (queued by an older version) makes nothing either.
    One that starts later than SUMMARY_LATEST_START after its press makes
    nothing and marks the summary failed, if its press still stands.

    The result is stored as current (completed) only when the run's grading
    did not change while it was made. Otherwise it is stored as out of date
    (pending), and nothing more is queued.
    """
    asked = _press_time(asked_at)
    if asked is None:
        logger.info(
            "eval_summary_job_without_a_press",
            test_execution_id=str(test_execution_id),
        )
        return
    # The press's own claim. A job writes only while the run still carries it,
    # or, once it has started, its own start stamp.
    mine = {
        "id": test_execution_id,
        "eval_explanation_summary_status": Summary.RUNNING,
        "eval_explanation_summary_last_updated": asked,
    }
    started_at = None
    try:
        logger.info(
            f"Starting eval explanation summary calculation for test_execution: {test_execution_id}"
        )

        now = timezone.now()
        if now > asked + SUMMARY_LATEST_START:
            marked = TestExecution.objects.filter(**mine).update(
                eval_explanation_summary_status=Summary.FAILED,
                eval_explanation_summary_last_updated=now,
            )
            logger.warning(
                "eval_summary_job_started_too_late",
                test_execution_id=str(test_execution_id),
                marked_failed=bool(marked),
            )
            return

        test_execution = TestExecution.objects.get(id=test_execution_id)

        # Restamped at the start, so a second delivery of this job finds the
        # press's claim gone and makes nothing.
        started_at = asked + STARTED
        claimed = TestExecution.objects.filter(**mine).update(
            eval_explanation_summary_last_updated=started_at,
        )
        if not claimed:
            logger.info(
                "eval_summary_press_no_longer_stands",
                test_execution_id=str(test_execution_id),
            )
            return
        mine = {
            "id": test_execution_id,
            "eval_explanation_summary_last_updated": started_at,
        }

        before = _grading_digest(test_execution)
        summary = _get_cluster_dict_by_eval(
            test_execution.run_test, execution_id=test_execution_id
        )
        changed = _grading_digest(test_execution) != before
        stored_at = timezone.now()
        # Running, or moved off it by another summary job that failed or by
        # a refresh that could not be queued. A summary another job stored
        # as current is left as it is: a later verdict would have marked it
        # out of date.
        written = (
            TestExecution.objects.filter(
                id=test_execution_id,
                eval_explanation_summary_last_updated=started_at,
            )
            .exclude(eval_explanation_summary_status=Summary.COMPLETED)
            .update(
                eval_explanation_summary=summary,
                eval_explanation_summary_last_updated=stored_at,
                eval_explanation_summary_status=(
                    Summary.PENDING if changed else Summary.COMPLETED
                ),
            )
        )
        if written and not changed and _grading_digest(test_execution) != before:
            # A verdict committed between the last look and the write.
            TestExecution.objects.filter(
                id=test_execution_id,
                eval_explanation_summary_status=Summary.COMPLETED,
                eval_explanation_summary_last_updated=stored_at,
            ).update(eval_explanation_summary_status=Summary.PENDING)

        logger.info(
            "eval_summary_stored",
            test_execution_id=str(test_execution_id),
            out_of_date=changed,
            kept_another_jobs_summary=not written,
        )

    except TestExecution.DoesNotExist:
        logger.error(f"TestExecution {test_execution_id} not found")
        return
    except Exception as e:
        logger.exception(f"Error calculating eval explanation summary: {e}")
        try:
            # By id, not through the row read above (which may be what
            # failed), and only under this job's claim: its press's before it
            # started, its own after. A current summary is left as it is.
            TestExecution.objects.filter(**mine).exclude(
                eval_explanation_summary_status=Summary.COMPLETED
            ).update(
                eval_explanation_summary_status=Summary.FAILED,
                eval_explanation_summary_last_updated=timezone.now(),
            )
        except Exception:
            # The database itself is gone: the status stays running and is
            # read as failed once SUMMARY_JOB_GIVE_UP passes.
            logger.exception(
                "eval_summary_failure_not_recorded",
                test_execution_id=str(test_execution_id),
            )
        return


def _press_time(asked_at) -> datetime | None:
    """The press's stamp, handed over as an ISO time."""
    if isinstance(asked_at, datetime):
        return asked_at
    if isinstance(asked_at, str):
        return parse_datetime(asked_at)
    return None


@failure_marker("run_eval_summary_task")
def mark_eval_summary_failed(test_execution_id, asked_at=None):
    """Mark failed the summary of a job that died without recording its end
    (never started, stopped heartbeating, or ran past its limit).

    Only the press's own row: still running with the press's stamp (the job
    never started) or its start stamp. A later press's, or one the job ended
    itself, is left alone, and a second run finds nothing to change.
    """
    asked = _press_time(asked_at)
    if asked is None:
        return
    marked = fail_summary_claim(test_execution_id, asked)
    logger.warning(
        "eval_summary_job_died_marked_failed",
        test_execution_id=str(test_execution_id),
        marked_failed=bool(marked),
    )


def fail_summary_claim(test_execution_id, asked: datetime) -> int:
    """Fail the summary claimed at ``asked`` if it is still running under that
    claim: the claim's stamp (its job never started) or its start stamp. One
    conditional update; a later claim's row is left alone."""
    return TestExecution.objects.filter(
        id=test_execution_id,
        eval_explanation_summary_status=Summary.RUNNING,
        eval_explanation_summary_last_updated__in=(asked, asked + STARTED),
    ).update(
        eval_explanation_summary_status=Summary.FAILED,
        eval_explanation_summary_last_updated=timezone.now(),
    )
