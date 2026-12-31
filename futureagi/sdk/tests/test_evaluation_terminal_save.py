"""A background evaluation settles its row, or its activity fails and is retried."""

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.db import DataError, InterfaceError, OperationalError, connection
from django.utils import timezone
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from model_hub.models.error_localizer_model import ErrorLocalizerTask
from model_hub.models.evaluation import Evaluation, StatusChoices
from sdk.tests import test_evaluations as evaluation_fixtures
from tfc.temporal.evaluations import activities
from tfc.temporal.evaluations.types import RunSingleEvaluationInput

eval_template = evaluation_fixtures.eval_template

RUN_EVAL = "sdk.utils.evaluations._run_eval"
INLINE_EVAL = "tracer.utils.inline_evals.trigger_inline_eval"
LOCALIZER = "model_hub.tasks.user_evaluation.trigger_error_localization_for_standalone"
OUTAGE_TEXT = "server closed the connection unexpectedly"

EVAL_RESULT = {
    "data": {"score": 1},
    "reason": "ok",
    "runtime": 1,
    "model": "test-model",
    "metrics": [],
    "metadata": {},
    "output": "score",
    "value": 1,
}


@pytest.fixture(autouse=True)
def _keep_test_connection():
    """Closing old connections inside a test transaction ends the test's own."""
    with patch.object(activities, "close_old_connections"):
        yield


@pytest.fixture
def evaluation(user, organization, workspace, eval_template):
    return Evaluation.no_workspace_objects.create(
        user=user,
        organization=organization,
        workspace=workspace,
        eval_template=eval_template,
        input_data={"input": "hello", "output": "world"},
        status=StatusChoices.PENDING,
    )


def _run(evaluation, **run_eval):
    with patch(RUN_EVAL, **run_eval), patch(INLINE_EVAL):
        return activities._run_single_evaluation_sync(str(evaluation.pk))


def _enable_localizer(evaluation):
    Evaluation.no_workspace_objects.filter(pk=evaluation.pk).update(
        error_localizer_enabled=True
    )


def _localizer_tasks(evaluation):
    return ErrorLocalizerTask.no_workspace_objects.filter(source_id=evaluation.pk)


def _localizer_insert_fails_with(condition):
    """Make PostgreSQL itself fail the insert with the named error condition."""

    def fail_insert(execute, sql, params, many, context):
        if 'INSERT INTO "error_localizer_task"' in sql:
            sql, params = f"DO $$ BEGIN RAISE {condition}; END $$", None
        return execute(sql, params, many, context)

    return connection.execute_wrapper(fail_insert)


def _set_status(evaluation, status):
    Evaluation.no_workspace_objects.filter(pk=evaluation.pk).update(status=status)


@pytest.mark.django_db
@pytest.mark.parametrize("error_class", [OperationalError, InterfaceError])
def test_a_result_that_meets_an_outage_is_raised_and_the_retry_stores_it(
    evaluation, error_class
):
    outage = error_class(OUTAGE_TEXT)
    with patch.object(Evaluation, "save", side_effect=outage):
        with pytest.raises(error_class) as raised:
            _run(evaluation, return_value=EVAL_RESULT)

    assert raised.value is outage
    evaluation.refresh_from_db()
    assert evaluation.status == StatusChoices.PROCESSING
    assert evaluation.error_message is None

    outcome = _run(evaluation, return_value=EVAL_RESULT)

    assert outcome["status"] == StatusChoices.COMPLETED
    evaluation.refresh_from_db()
    assert evaluation.status == StatusChoices.COMPLETED
    assert evaluation.reason == "ok"


@pytest.mark.django_db
def test_a_failure_that_meets_an_outage_is_raised_and_the_retry_stores_it(evaluation):
    rows = Evaluation.no_workspace_objects
    real_filter = rows.filter
    database = {"down": False}

    def filter_rows(*args, **kwargs):
        if database["down"]:
            raise OperationalError(OUTAGE_TEXT)
        return real_filter(*args, **kwargs)

    def fail_as_the_database_goes_down(**_kwargs):
        database["down"] = True
        raise RuntimeError("engine failed")

    with patch.object(rows, "filter", side_effect=filter_rows):
        with pytest.raises(OperationalError):
            _run(evaluation, side_effect=fail_as_the_database_goes_down)

    evaluation.refresh_from_db()
    assert evaluation.status == StatusChoices.PROCESSING

    outcome = _run(evaluation, side_effect=RuntimeError("engine failed"))

    assert outcome["status"] == "FAILED"
    evaluation.refresh_from_db()
    assert evaluation.status == StatusChoices.FAILED
    assert evaluation.error_message == outcome["error"]


@pytest.mark.django_db
def test_a_result_the_database_refuses_is_stored_as_a_failure(evaluation):
    with patch.object(Evaluation, "save", side_effect=DataError("invalid value")):
        outcome = _run(evaluation, return_value=EVAL_RESULT)

    assert outcome["status"] == "FAILED"
    evaluation.refresh_from_db()
    assert evaluation.status == StatusChoices.FAILED
    assert evaluation.error_message == outcome["error"]
    assert evaluation.value is None


@pytest.mark.django_db
def test_the_result_and_its_inline_eval_are_stored_together(evaluation):
    with (
        patch(RUN_EVAL, return_value=EVAL_RESULT),
        patch(INLINE_EVAL, side_effect=OperationalError(OUTAGE_TEXT)),
        pytest.raises(OperationalError),
    ):
        activities._run_single_evaluation_sync(str(evaluation.pk))

    evaluation.refresh_from_db()
    assert evaluation.status == StatusChoices.PROCESSING
    assert evaluation.value is None

    with (
        patch(RUN_EVAL, return_value=EVAL_RESULT),
        patch(INLINE_EVAL) as inline_eval,
    ):
        outcome = activities._run_single_evaluation_sync(str(evaluation.pk))

    assert outcome["status"] == StatusChoices.COMPLETED
    inline_eval.assert_called_once()


@pytest.mark.django_db
def test_a_localizer_insert_that_meets_an_outage_rolls_back_the_result(evaluation):
    _enable_localizer(evaluation)

    with _localizer_insert_fails_with("query_canceled"):
        with pytest.raises(OperationalError):
            _run(evaluation, return_value=EVAL_RESULT)

    evaluation.refresh_from_db()
    assert evaluation.status == StatusChoices.PROCESSING
    assert evaluation.value is None
    assert evaluation.error_message is None
    assert evaluation.error_localizer_id is None
    assert not _localizer_tasks(evaluation).exists()

    outcome = _run(evaluation, return_value=EVAL_RESULT)

    assert outcome["status"] == StatusChoices.COMPLETED
    evaluation.refresh_from_db()
    assert evaluation.status == StatusChoices.COMPLETED
    assert evaluation.error_localizer_id == _localizer_tasks(evaluation).get().pk


@pytest.mark.django_db
def test_a_localizer_task_the_database_refuses_is_stored_as_a_failure(evaluation):
    _enable_localizer(evaluation)

    with _localizer_insert_fails_with("data_exception"):
        outcome = _run(evaluation, return_value=EVAL_RESULT)

    assert outcome["status"] == "FAILED"
    evaluation.refresh_from_db()
    assert evaluation.status == StatusChoices.FAILED
    assert evaluation.error_message == outcome["error"]
    assert evaluation.value is None
    assert not _localizer_tasks(evaluation).exists()


@pytest.mark.django_db
def test_a_localizer_that_did_not_start_leaves_the_result_stored(evaluation):
    _enable_localizer(evaluation)
    with patch(LOCALIZER, return_value=None) as localizer:
        outcome = _run(evaluation, return_value=EVAL_RESULT)

    localizer.assert_called_once()
    assert outcome["status"] == StatusChoices.COMPLETED
    evaluation.refresh_from_db()
    assert evaluation.status == StatusChoices.COMPLETED
    assert evaluation.error_localizer_id is None


@pytest.mark.django_db
@pytest.mark.parametrize("settled", [StatusChoices.COMPLETED, StatusChoices.FAILED])
def test_a_settled_row_is_not_run_again(evaluation, settled):
    _set_status(evaluation, settled)
    run_eval = Mock(return_value=EVAL_RESULT)

    outcome = _run(evaluation, new=run_eval)

    assert outcome == {"evaluation_id": str(evaluation.pk), "status": settled}
    run_eval.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("settled", [StatusChoices.COMPLETED, StatusChoices.FAILED])
@pytest.mark.parametrize("evaluator_fails", [False, True])
def test_a_late_attempt_does_not_overwrite_a_settled_row(
    evaluation, settled, evaluator_fails
):
    def settle_during_the_run(**_kwargs):
        Evaluation.no_workspace_objects.filter(pk=evaluation.pk).update(
            status=settled, reason="settled elsewhere"
        )
        if evaluator_fails:
            raise RuntimeError("engine failed")
        return EVAL_RESULT

    with (
        patch(RUN_EVAL, side_effect=settle_during_the_run),
        patch(INLINE_EVAL) as inline_eval,
    ):
        outcome = activities._run_single_evaluation_sync(str(evaluation.pk))

    assert outcome == {"evaluation_id": str(evaluation.pk), "status": settled}
    inline_eval.assert_not_called()
    evaluation.refresh_from_db()
    assert evaluation.status == settled
    assert evaluation.reason == "settled elsewhere"
    assert evaluation.error_message is None


@pytest.mark.django_db
def test_every_attempt_renews_the_claim(evaluation):
    old = timezone.now() - timedelta(days=2)
    Evaluation.no_workspace_objects.filter(pk=evaluation.pk).update(
        status=StatusChoices.PROCESSING, updated_at=old
    )
    claims = []

    def read_claim(**_kwargs):
        row = Evaluation.no_workspace_objects.get(pk=evaluation.pk)
        claims.append((row.status, row.updated_at))
        return EVAL_RESULT

    _run(evaluation, side_effect=read_claim)

    [(status, claimed_at)] = claims
    assert status == StatusChoices.PROCESSING
    assert claimed_at > timezone.now() - timedelta(minutes=5)


def _sync_run_raising(error):
    def run(_evaluation_id):
        raise error

    return patch.object(activities, "_run_single_evaluation_sync", run)


async def test_the_activity_fails_retryably_when_the_row_is_not_settled():
    with _sync_run_raising(OperationalError(OUTAGE_TEXT)):
        with pytest.raises(ApplicationError) as raised:
            await ActivityEnvironment().run(
                activities.run_single_evaluation_activity,
                RunSingleEvaluationInput(evaluation_id="evaluation-1"),
            )

    assert raised.value.non_retryable is False
    assert raised.value.type == "OperationalError"
    # Temporal stores the message and the cause of a failed activity.
    assert OUTAGE_TEXT not in str(raised.value)
    assert raised.value.__cause__ is None


async def test_the_activity_reports_a_missing_row_without_a_retry():
    with _sync_run_raising(Evaluation.DoesNotExist("evaluation not found")):
        output = await ActivityEnvironment().run(
            activities.run_single_evaluation_activity,
            RunSingleEvaluationInput(evaluation_id="evaluation-1"),
        )

    assert output.evaluation_id == "evaluation-1"
    assert output.status == "FAILED"
