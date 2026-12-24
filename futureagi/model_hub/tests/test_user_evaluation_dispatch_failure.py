"""A failed dispatch must not leave unqueued evaluations marked running."""

from unittest.mock import patch

import pytest

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.tasks import user_evaluation


@pytest.mark.django_db
def test_unqueued_evaluations_get_their_previous_status_back():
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
    queued = []

    def fail_after_first(args):
        if queued:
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
