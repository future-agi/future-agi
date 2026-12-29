"""Pin where the dataset runner gets the evaluator class in both switch states."""

import pytest
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from evaluations.engine.registry import get_eval_class
from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.eval_template_as_of import TemplateCopyNotSaveable
from model_hub.views.eval_runner import EvaluationRunner

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("enabled", [0, 1])
def test_the_dataset_runner_takes_the_evaluator_class_from_the_resolved_version(
    enabled,
):
    org = Organization.objects.create(name="Runner class today org")
    user = User.objects.create_user(
        email="runner-class-today@example.invalid",
        name="Runner class today tester",
        organization=org,
    )
    ws = Workspace.objects.create(
        name="Runner class today workspace",
        organization=org,
        created_by=user,
    )
    dataset = Dataset.objects.create(
        name="Runner class today dataset",
        organization=org,
        workspace=ws,
    )
    template = EvalTemplate.objects.create(
        name="Runner class today template",
        organization=org,
        workspace=ws,
        config={"eval_type_id": "CustomPromptEvaluator"},
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        config_snapshot={"eval_type_id": "ContainsValidLink"},
    )
    metric = UserEvalMetric.objects.create(
        name="Runner class today metric",
        dataset=dataset,
        organization=org,
        workspace=ws,
        template=template,
        config={"mapping": {}},
    )
    Column.objects.create(
        name="Runner class today score",
        dataset=dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        data_type="text",
    )

    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=enabled):
        runner = EvaluationRunner(
            user_eval_metric_id=metric.id, update_metric_status=False
        )
        runner.load_user_eval_metric()

    assert runner.eval_class is get_eval_class("ContainsValidLink")
    assert runner.eval_class is not get_eval_class("CustomPromptEvaluator")
    if enabled:
        with pytest.raises(TemplateCopyNotSaveable):
            runner.eval_template.save()
