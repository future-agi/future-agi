"""Stable evaluator comparison identities across per-experiment bindings."""

import uuid

import pytest

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion, UserEvalMetric
from model_hub.services.evaluator_comparison_identity import with_comparison_identity


pytestmark = pytest.mark.django_db


def _metric(dataset, template, user, name="Qa2 score", config=None):
    return UserEvalMetric.no_workspace_objects.create(
        id=uuid.uuid4(),
        name=name,
        organization=dataset.organization,
        workspace=dataset.workspace,
        template=template,
        dataset=dataset,
        config=config or {"config": {"threshold": 0.5}},
        user=user,
    )


def _pin(metric, version):
    return {
        "metric_id": str(metric.id),
        "evaluator_version_id": str(version.id),
        "template_id": str(version.eval_template_id),
        "version_number": version.version_number,
        "binding_config": metric.config,
        "binding_model": metric.model,
        "config_snapshot": version.config_snapshot,
        "criteria": version.criteria,
        "model": version.model,
        "output_type_normalized": version.output_type_normalized,
        "pass_threshold": version.pass_threshold,
        "choice_scores": version.choice_scores,
    }


def test_equivalent_per_experiment_metrics_use_one_comparison_key(
    organization, workspace, user
):
    dataset = Dataset.no_workspace_objects.create(
        name="comparison identity",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    DatasetVersion.no_workspace_objects.create(dataset=dataset)
    template = EvalTemplate.no_workspace_objects.create(
        name=f"comparison-{uuid.uuid4().hex}",
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="llm",
    )
    version = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot={"prompt": "same"},
    )
    first = _metric(dataset, template, user)
    second = _metric(dataset, template, user)

    first_key = with_comparison_identity(
        _pin(first, version), first, version, dataset
    )["comparison"]["metric_id"]
    second_key = with_comparison_identity(
        _pin(second, version), second, version, dataset
    )["comparison"]["metric_id"]

    assert first_key == second_key == min(str(first.id), str(second.id))


def test_different_eval_config_does_not_share_comparison_key(
    organization, workspace, user
):
    dataset = Dataset.no_workspace_objects.create(
        name="comparison identity distinct",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"comparison-distinct-{uuid.uuid4().hex}",
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="llm",
    )
    version = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot={"prompt": "same"},
    )
    first = _metric(dataset, template, user, config={"config": {"threshold": 0.5}})
    second = _metric(dataset, template, user, config={"config": {"threshold": 0.9}})

    first_key = with_comparison_identity(
        _pin(first, version), first, version, dataset
    )["comparison"]["metric_id"]
    second_key = with_comparison_identity(
        _pin(second, version), second, version, dataset
    )["comparison"]["metric_id"]

    assert first_key != second_key
