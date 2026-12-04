"""Pin where the dataset runner gets the evaluator class today."""

import pytest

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
from model_hub.views.eval_runner import EvaluationRunner
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def test_today_the_dataset_runner_takes_the_evaluator_class_from_the_default_version():
    org = Organization.objects.create(name="Runner class today org")
    user = User.objects.create_user(
        email="runner-class-today@example.invalid",
        name="Runner class today tester",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    ws = Workspace.objects.create(
        name="Runner class today workspace",
        organization=org,
        is_default=True,
        is_active=True,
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
        organization=org,
        workspace=ws,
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

    runner = EvaluationRunner(user_eval_metric_id=metric.id, update_metric_status=False)
    runner.load_user_eval_metric()

    assert runner.eval_class is get_eval_class("ContainsValidLink")
    assert runner.eval_class is not get_eval_class("CustomPromptEvaluator")
