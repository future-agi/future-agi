"""A failed dispatch must not leave unqueued evaluations marked running."""

from unittest.mock import patch

import pytest
from temporalio.exceptions import WorkflowAlreadyStartedError

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.tasks import user_evaluation


def _create_pending_metrics():
    organization = Organization.objects.create(name="Dispatch failure test")
    user = User.objects.create_user(
        email="dispatch@example.invalid", name="Tester", organization=organization
    )
    workspace = Workspace.objects.create(
        name="Dispatch workspace", organization=organization, created_by=user
    )
    scope = {"organization": organization, "workspace": workspace}
    dataset = Dataset.objects.create(name="Dispatch dataset", **scope)
    template = EvalTemplate.objects.create(name="Dispatch template", config={}, **scope)
    previous = {}
    for index, status in enumerate(
        [
            StatusType.NOT_STARTED.value,
            StatusType.EXPERIMENT_EVALUATION.value,
            StatusType.OPTIMIZATION_EVALUATION.value,
        ]
        * 2
    ):
        metric = UserEvalMetric.objects.create(
            name=f"Dispatch metric {index}",
            dataset=dataset,
            template=template,
            config={"mapping": {}},
            status=status,
            **scope,
        )
        previous[str(metric.id)] = status
    return previous


@pytest.mark.django_db
def test_unqueued_evaluations_get_their_previous_status_back():
    previous = _create_pending_metrics()
    queued = []
    seen_task_ids = []

    def fail_after_first(args, task_id=None):
        if queued:
            seen_task_ids.append(task_id)
            raise RuntimeError("queue unavailable")
        queued.append(args[0]["eval_id"])

    with (
        patch.object(user_evaluation, "close_old_connections"),
        patch.object(
            user_evaluation.process_evaluation_single_task,
            "apply_async",
            side_effect=fail_after_first,
        ),
        pytest.raises(RuntimeError, match="queue unavailable"),
    ):
        user_evaluation.execute_evaluation._original_func()

    actual = {
        str(metric.id): metric.status
        for metric in UserEvalMetric.objects.filter(id__in=previous)
    }
    assert actual == {**previous, queued[0]: StatusType.RUNNING.value}
    assert len(seen_task_ids) == 2
    assert seen_task_ids[0] is not None
    assert seen_task_ids[0] == seen_task_ids[1]


@pytest.mark.django_db
def test_accepted_dispatch_whose_reply_was_lost_is_not_reset_or_double_billed():
    previous = _create_pending_metrics()
    dispatched_task_ids: dict[str, list[str | None]] = {}
    lost_reply_eval_id: list[str] = []

    def lose_second_reply_then_report_already_started(args, task_id=None):
        eval_id = args[0]["eval_id"]
        attempts = dispatched_task_ids.setdefault(eval_id, [])
        attempts.append(task_id)
        if len(dispatched_task_ids) == 2 and len(attempts) == 1:
            lost_reply_eval_id.append(eval_id)
            raise TimeoutError("dispatch acknowledgement timed out")
        if (
            lost_reply_eval_id
            and eval_id == lost_reply_eval_id[0]
            and len(attempts) == 2
        ):
            raise WorkflowAlreadyStartedError(f"task-{task_id}", "TaskRunnerWorkflow")

    with (
        patch.object(user_evaluation, "close_old_connections"),
        patch.object(
            user_evaluation.process_evaluation_single_task,
            "apply_async",
            side_effect=lose_second_reply_then_report_already_started,
        ),
    ):
        user_evaluation.execute_evaluation._original_func()

    assert len(lost_reply_eval_id) == 1
    second_id = lost_reply_eval_id[0]
    assert len(dispatched_task_ids[second_id]) == 2
    assert dispatched_task_ids[second_id][0] is not None
    assert dispatched_task_ids[second_id][0] == dispatched_task_ids[second_id][1]
    actual = {
        str(metric.id): metric.status
        for metric in UserEvalMetric.objects.filter(id__in=previous)
    }
    assert actual == dict.fromkeys(previous, StatusType.RUNNING.value)

    # A later genuine rerun of the same evaluation must get a fresh task_id.
    UserEvalMetric.objects.filter(id=second_id).update(
        status=StatusType.NOT_STARTED.value
    )
    rerun_task_ids: list[str | None] = []

    def capture_rerun(args, task_id=None):
        rerun_task_ids.append(task_id)

    with (
        patch.object(user_evaluation, "close_old_connections"),
        patch.object(
            user_evaluation.process_evaluation_single_task,
            "apply_async",
            side_effect=capture_rerun,
        ),
    ):
        user_evaluation.execute_evaluation._original_func()

    assert len(rerun_task_ids) == 1
    assert rerun_task_ids[0] is not None
    assert rerun_task_ids[0] != dispatched_task_ids[second_id][0]


@pytest.mark.django_db
def test_double_timeout_keeps_ambiguous_eval_running_and_restores_unattempted():
    previous = _create_pending_metrics()
    first_id: list[str] = []
    ambiguous_id: list[str] = []

    def timeout_on_second(args, task_id=None):
        eval_id = args[0]["eval_id"]
        if not first_id:
            first_id.append(eval_id)
            return
        if not ambiguous_id:
            ambiguous_id.append(eval_id)
        raise TimeoutError("temporal still unreachable")

    with (
        patch.object(user_evaluation, "close_old_connections"),
        patch.object(
            user_evaluation.process_evaluation_single_task,
            "apply_async",
            side_effect=timeout_on_second,
        ),
        pytest.raises(TimeoutError, match="temporal still unreachable"),
    ):
        user_evaluation.execute_evaluation._original_func()

    actual = {
        str(metric.id): metric.status
        for metric in UserEvalMetric.objects.filter(id__in=previous)
    }
    assert actual == {
        **previous,
        first_id[0]: StatusType.RUNNING.value,
        ambiguous_id[0]: StatusType.RUNNING.value,
    }
