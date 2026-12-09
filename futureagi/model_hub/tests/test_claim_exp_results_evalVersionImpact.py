"""Claim proof for Results' exact version-adoption and confirmation payloads.

Reuse the native stored-output fixtures, not replacement views or serializers.
The preview and execution happy paths are also covered by
``test_eval_version_impact`` and ``test_eval_version_rescore``.
"""

from copy import deepcopy
from unittest.mock import patch

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.tests import test_selected_stored_evaluations as selected
from model_hub.tests.test_eval_version_rescore import version_for
from model_hub.tests.eval_version_rewrite import allow_content_rewrites

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
tenants = selected.tenants
native_fixture_evaluator = selected.native_fixture_evaluator
own_key_route = selected.own_key_route


def adoption(world, metric, target):
    return (
        f"/model-hub/develops/{world['dataset'].id}/"
        f"edit_and_run_user_eval/{metric.id}/",
        {
            "experiment_id": str(world["experiment"].id),
            "run": False,
            "pinned_version_id": str(target.id),
            "config": {},
        },
    )


def metric_state(metric):
    metric.refresh_from_db()
    return (
        metric.pinned_version_id,
        deepcopy(metric.config),
        metric.model,
        metric.status,
    )


def test_claim_adoption_only_changes_future_pin_and_keeps_stored_runs(tenants):
    actor = tenants["a"]
    world, _, _, _, metric = selected._world(actor)
    target = version_for(metric)
    before_metric = metric_state(metric)
    before_runs = selected._stored_state(world["experiment"])
    before_versions = list(
        EvalTemplateVersion.objects.filter(eval_template=metric.template)
        .order_by("id")
        .values()
    )
    path, body = adoption(world, metric, target)
    with (
        selected._no_scoring(),
        patch(selected.native.START) as start,
        patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as task,
    ):
        response = actor["client"].post(path, body, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["status"] is True
    assert start.call_count == task.call_count == 0
    assert metric_state(metric) == (target.id, *before_metric[1:])
    assert selected._stored_state(world["experiment"]) == before_runs
    assert (
        list(
            EvalTemplateVersion.objects.filter(eval_template=metric.template)
            .order_by("id")
            .values()
        )
        == before_versions
    )


def test_claim_other_organization_cannot_preview_or_adopt_native_binding(tenants):
    world, _, parent, _, metric = selected._world(tenants["a"])
    target = version_for(metric)
    before_metric = metric_state(metric)
    before_runs = selected._stored_state(world["experiment"])
    path, body = adoption(world, metric, target)
    foreign = tenants["b"]["client"]
    with selected._no_scoring(), patch(selected.native.START) as start:
        preview = foreign.get(
            f"/model-hub/eval-templates/{metric.template_id}/versions/v2/preview/",
            {"run_id": str(parent.run_id), "metric_id": str(metric.id)},
        )
        response = foreign.post(path, body, format="json")
    assert preview.status_code == 404, preview.content
    assert response.status_code == 404, response.content
    assert start.call_count == 0
    assert metric_state(metric) == before_metric
    assert selected._stored_state(world["experiment"]) == before_runs


def test_claim_other_organization_cannot_confirm_versioned_native_rerun(tenants):
    world, links, parent, _, metric = selected._world(tenants["a"])
    target = version_for(metric)
    before_metric = metric_state(metric)
    before_runs = selected._stored_state(world["experiment"])
    body = {
        **selected._body("leaderboard", world, links, parent, metric),
        "evaluator_version_ids": {str(metric.id): str(target.id)},
    }
    with selected._no_scoring():
        response, start = selected._post(tenants["b"], world, body)
    # This existing endpoint uses 400 for an inaccessible experiment, not 404.
    assert response.status_code == 400, response.content
    assert response.json()["result"] == "Experiment not found."
    assert start.call_count == 0
    assert metric_state(metric) == before_metric
    assert selected._stored_state(world["experiment"]) == before_runs


def shared_template(metric):
    # System templates can have both shared and tenant-stamped saved versions.
    EvalTemplate.no_workspace_objects.filter(pk=metric.template_id).update(
        owner=OwnerChoices.SYSTEM.value, organization=None, workspace=None
    )
    metric.template.refresh_from_db()


def version_state(metric):
    return list(
        EvalTemplateVersion.objects.filter(eval_template_id=metric.template_id)
        .order_by("id")
        .values()
    )


@pytest.mark.parametrize("template_owner", ["user", "system"])
@pytest.mark.parametrize("foreign_scope", ["organization", "workspace"])
@pytest.mark.parametrize("selection", ["uuid", "latest"])
def test_adoption_refuses_same_template_version_outside_dataset_scope(
    tenants, template_owner, foreign_scope, selection
):
    actor = tenants["a"]
    world, _, _, _, metric = selected._world(actor)
    target = version_for(metric)
    if template_owner == "system":
        shared_template(metric)
    if foreign_scope == "organization":
        with allow_content_rewrites():
            EvalTemplateVersion.objects.filter(pk=target.pk).update(
                organization=tenants["b"]["org"], workspace=None
            )
    else:
        other_workspace = Workspace.no_workspace_objects.create(
            organization=actor["org"],
            name="Other version workspace",
            is_active=True,
            created_by=actor["user"],
        )
        with allow_content_rewrites():
            EvalTemplateVersion.objects.filter(pk=target.pk).update(
                workspace=other_workspace
            )
    before_metric = UserEvalMetric.no_workspace_objects.values().get(pk=metric.pk)
    before_runs = selected._stored_state(world["experiment"])
    before_versions = version_state(metric)
    path, body = adoption(world, metric, target)
    if selection == "latest":
        body["pinned_version_id"] = "latest"
    with (
        selected._no_scoring(),
        patch(selected.native.START) as start,
        patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as task,
    ):
        response = actor["client"].post(path, body, format="json")
    assert response.status_code == 400, response.content
    assert response.json()["status"] is False
    assert response.json()["result"] == "Selected version not found"
    assert start.call_count == task.call_count == 0
    assert (
        UserEvalMetric.no_workspace_objects.values().get(pk=metric.pk) == before_metric
    )
    assert selected._stored_state(world["experiment"]) == before_runs
    assert version_state(metric) == before_versions


@pytest.mark.parametrize("version_scope", ["shared", "tenant"])
@pytest.mark.parametrize("selection", ["uuid", "latest", None])
def test_shared_template_adoption_preserves_available_versions_and_unpinning(
    tenants, version_scope, selection
):
    actor = tenants["a"]
    world, _, _, _, metric = selected._world(actor)
    target = version_for(metric)
    shared_template(metric)
    if version_scope == "shared":
        # QuerySet.update keeps these explicitly null instead of model stamping.
        with allow_content_rewrites():
            EvalTemplateVersion.objects.filter(pk=target.pk).update(
                organization=None, workspace=None
            )
    before_metric = metric_state(metric)
    before_runs = selected._stored_state(world["experiment"])
    before_versions = version_state(metric)
    path, body = adoption(world, metric, target)
    body["pinned_version_id"] = str(target.id) if selection == "uuid" else selection
    with (
        selected._no_scoring(),
        patch(selected.native.START) as start,
        patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as task,
    ):
        response = actor["client"].post(path, body, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["status"] is True
    assert start.call_count == task.call_count == 0
    expected_pin = None if selection is None else target.id
    assert metric_state(metric) == (expected_pin, *before_metric[1:])
    assert selected._stored_state(world["experiment"]) == before_runs
    assert version_state(metric) == before_versions


@pytest.mark.parametrize("template_owner", ["user", "system"])
@pytest.mark.parametrize("selection", ["uuid", "latest"])
@pytest.mark.parametrize(
    "version_scope",
    ["default", "foreign_organization", "foreign_workspace", "nondefault_workspace"],
)
def test_legacy_dataset_adoption_uses_authorized_default_workspace(
    tenants, template_owner, selection, version_scope
):
    actor = tenants["a"]
    assert actor["workspace"].is_default is True
    world, _, _, _, metric = selected._world(actor)
    target = version_for(metric)
    assert (target.organization_id, target.workspace_id) == (
        actor["org"].id,
        actor["workspace"].id,
    )
    if template_owner == "system":
        shared_template(metric)
    # Adoption must not relabel the legacy dataset's stored tenancy. The
    # authenticated client still selects its same-organization default workspace.
    dataset_id = world["dataset"].id
    Dataset.no_workspace_objects.filter(pk=dataset_id).update(workspace=None)
    before_dataset = Dataset.no_workspace_objects.values().get(pk=dataset_id)
    assert before_dataset["workspace_id"] is None
    if version_scope == "foreign_organization":
        with allow_content_rewrites():
            EvalTemplateVersion.objects.filter(pk=target.pk).update(
                organization=tenants["b"]["org"], workspace=None
            )
    elif version_scope == "foreign_workspace":
        with allow_content_rewrites():
            EvalTemplateVersion.objects.filter(pk=target.pk).update(
                organization=None, workspace=tenants["b"]["workspace"]
            )
    elif version_scope == "nondefault_workspace":
        other_workspace = Workspace.no_workspace_objects.create(
            organization=actor["org"],
            name="Nondefault version workspace",
            is_default=False,
            is_active=True,
            created_by=actor["user"],
        )
        with allow_content_rewrites():
            EvalTemplateVersion.objects.filter(pk=target.pk).update(
                workspace=other_workspace
            )
    before_metric = UserEvalMetric.no_workspace_objects.values().get(pk=metric.pk)
    before_state = metric_state(metric)
    before_runs = selected._stored_state(world["experiment"])
    before_versions = version_state(metric)
    path, body = adoption(world, metric, target)
    if selection == "latest":
        body["pinned_version_id"] = "latest"
    with (
        selected._no_scoring(),
        patch(selected.native.START) as start,
        patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as task,
    ):
        response = actor["client"].post(path, body, format="json")
    if version_scope == "default":
        assert response.status_code == 200, response.content
        assert response.json()["status"] is True
        assert metric_state(metric) == (target.id, *before_state[1:])
        assert metric.organization_id == before_metric["organization_id"]
        assert metric.workspace_id == before_metric["workspace_id"]
    else:
        assert response.status_code == 400, response.content
        assert response.json()["status"] is False
        assert response.json()["result"] == "Selected version not found"
        assert (
            UserEvalMetric.no_workspace_objects.values().get(pk=metric.pk)
            == before_metric
        )
    assert start.call_count == task.call_count == 0
    assert Dataset.no_workspace_objects.values().get(pk=dataset_id) == before_dataset
    assert selected._stored_state(world["experiment"]) == before_runs
    assert version_state(metric) == before_versions
