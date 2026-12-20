"""Tests for dataset eval edit refusal rollback paths.

Verifies that when EditAndRunUserEvalView refuses a request due to missing
required mapping keys or an unknown pinned version, the transaction rolls back
completely so the eval config, mapping, model, pinned version, and templates
remain unchanged.
"""

from __future__ import annotations

import copy
import uuid

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.eval_version_pinning import maybe_pin_new_version
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context

pytestmark = [pytest.mark.django_db]


@pytest.fixture
def organization(db):
    return Organization.objects.create(name="Edit Rollback Test Org")


@pytest.fixture
def user(db, organization):
    return User.objects.create_user(
        email="edit-rollback@example.com",
        password="testpassword123",
        name="Edit Rollback User",
        organization=organization,
    )


@pytest.fixture
def workspace(db, organization, user):
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    ws = Workspace.objects.create(
        name="Default Workspace",
        organization=organization,
        is_default=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    return ws


@pytest.fixture
def auth_client(user, organization, workspace):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    client.credentials(
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    set_workspace_context(
        workspace=workspace, organization=user.organization, user=user
    )
    yield client
    client.stop_workspace_injection()


@pytest.fixture
def dataset(db, organization, workspace):
    ds = Dataset.objects.create(
        name="Edit Rollback Dataset",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    ds.column_order = []
    ds.save()
    return ds


@pytest.fixture
def dataset_columns(db, dataset):
    output_col = Column.objects.create(
        name="Output Column",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    expected_col = Column.objects.create(
        name="Expected Column",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    alt_col = Column.objects.create(
        name="Alternate Output",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order.extend(
        [str(output_col.id), str(expected_col.id), str(alt_col.id)]
    )
    dataset.save()
    return output_col, expected_col, alt_col


@pytest.fixture
def source_template(db, organization, workspace):
    return EvalTemplate.objects.create(
        name="rollback-source-template",
        description="Original template",
        eval_id=982001,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        criteria="Compare output against expected",
        model="gpt-4o",
        config={
            "eval_type_id": "llm",
            "required_keys": ["output", "expected"],
            "rule_prompt": "Compare output against expected",
        },
    )


@pytest.fixture
def foreign_template(db, organization, workspace):
    return EvalTemplate.objects.create(
        name="rollback-foreign-template",
        description="Other template",
        eval_id=982002,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        criteria="Other criteria",
        model="gpt-4o",
        config={
            "eval_type_id": "llm",
            "required_keys": ["output"],
            "rule_prompt": "Check {{output}}",
        },
    )


def _initial_config():
    return {
        "config": {"rule_prompt": "Compare output against expected"},
        "mapping": {
            "output": "Output Column",
            "expected": "Expected Column",
        },
    }


@pytest.fixture
def eval_metric(
    db, dataset, dataset_columns, source_template, organization, workspace, user
):
    metric = UserEvalMetric.objects.create(
        name="Rollback Metric",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=source_template,
        model="gpt-4o",
        config=_initial_config(),
        status=StatusType.COMPLETED.value,
        user=user,
    )
    maybe_pin_new_version(
        metric,
        {"model": "gpt-4o", "config": _initial_config()},
        user=user,
        organization=organization,
        workspace=workspace,
    )
    metric.save()
    assert metric.pinned_version is not None
    return metric


def _edit_url(dataset, metric):
    return f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/"


class TestDatasetEvalEditRollbackPaths:
    """Refusals inside EditAndRunUserEvalView must roll back all writes."""

    def test_missing_mapping_keys_with_save_as_template_rolls_back(
        self, auth_client, dataset, eval_metric, source_template
    ):
        config_before = copy.deepcopy(eval_metric.config)
        mapping_before = copy.deepcopy(eval_metric.config["mapping"])
        pin_before = eval_metric.pinned_version_id
        model_before = eval_metric.model
        template_count_before = EvalTemplate.no_workspace_objects.count()
        version_count_before = EvalTemplateVersion.objects.count()

        response = auth_client.post(
            _edit_url(dataset, eval_metric),
            {
                "name": "rollback-missing-key-copy",
                "save_as_template": True,
                "model": "gpt-4o-mini",
                "config": {
                    "config": {
                        "rule_prompt": "Updated criteria"
                    },
                    "mapping": {"output": "Alternate Output"},
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "missing required key" in str(response.data).lower()
        assert "expected" in str(response.data).lower()

        eval_metric.refresh_from_db()
        assert eval_metric.template_id == source_template.id
        assert eval_metric.pinned_version_id == pin_before
        assert eval_metric.model == model_before
        assert eval_metric.config == config_before
        assert eval_metric.config["mapping"] == mapping_before
        assert not EvalTemplate.no_workspace_objects.filter(
            name="rollback-missing-key-copy"
        ).exists()
        assert EvalTemplate.no_workspace_objects.count() == template_count_before
        assert EvalTemplateVersion.objects.count() == version_count_before

    def test_missing_mapping_keys_without_save_as_template_leaves_metric_unchanged(
        self, auth_client, dataset, eval_metric, source_template
    ):
        config_before = copy.deepcopy(eval_metric.config)
        mapping_before = copy.deepcopy(eval_metric.config["mapping"])
        pin_before = eval_metric.pinned_version_id
        model_before = eval_metric.model
        version_count_before = EvalTemplateVersion.objects.count()

        response = auth_client.post(
            _edit_url(dataset, eval_metric),
            {
                "save_as_template": False,
                "model": "gpt-4o-mini",
                "config": {
                    "config": {
                        "rule_prompt": "Updated criteria"
                    },
                    "mapping": {"output": "Alternate Output"},
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "missing required key" in str(response.data).lower()
        assert "expected" in str(response.data).lower()

        eval_metric.refresh_from_db()
        assert eval_metric.template_id == source_template.id
        assert eval_metric.pinned_version_id == pin_before
        assert eval_metric.model == model_before
        assert eval_metric.config == config_before
        assert eval_metric.config["mapping"] == mapping_before
        assert EvalTemplateVersion.objects.count() == version_count_before

    def test_version_not_found_unknown_id_rolls_back_everything(
        self, auth_client, dataset, eval_metric, source_template
    ):
        config_before = copy.deepcopy(eval_metric.config)
        mapping_before = copy.deepcopy(eval_metric.config["mapping"])
        pin_before = eval_metric.pinned_version_id
        model_before = eval_metric.model
        template_count_before = EvalTemplate.no_workspace_objects.count()
        version_count_before = EvalTemplateVersion.objects.count()

        response = auth_client.post(
            _edit_url(dataset, eval_metric),
            {
                "save_as_template": False,
                "model": "gpt-4o-mini",
                "pinned_version_id": str(uuid.uuid4()),
                "config": {
                    "config": {
                        "rule_prompt": "Updated criteria"
                    },
                    "mapping": {
                        "output": "Alternate Output",
                        "expected": "Expected Column",
                    },
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Selected version not found" in str(response.data)

        eval_metric.refresh_from_db()
        assert eval_metric.template_id == source_template.id
        assert eval_metric.pinned_version_id == pin_before
        assert eval_metric.model == model_before
        assert eval_metric.config == config_before
        assert eval_metric.config["mapping"] == mapping_before
        assert EvalTemplate.no_workspace_objects.count() == template_count_before
        assert EvalTemplateVersion.objects.count() == version_count_before

    def test_version_not_found_foreign_template_version_rolls_back_everything(
        self,
        auth_client,
        dataset,
        eval_metric,
        source_template,
        foreign_template,
        organization,
        workspace,
        user,
    ):
        foreign_version = EvalTemplateVersion.objects.create_version(
            eval_template=foreign_template,
            criteria="Other criteria",
            model="gpt-4o",
            config_snapshot={"eval_type_id": "llm", "rule_prompt": "Check {{output}}"},
            user=user,
            organization=organization,
            workspace=workspace,
        )

        config_before = copy.deepcopy(eval_metric.config)
        mapping_before = copy.deepcopy(eval_metric.config["mapping"])
        pin_before = eval_metric.pinned_version_id
        model_before = eval_metric.model
        template_count_before = EvalTemplate.no_workspace_objects.count()
        version_count_before = EvalTemplateVersion.objects.count()

        response = auth_client.post(
            _edit_url(dataset, eval_metric),
            {
                "save_as_template": False,
                "model": "gpt-4o-mini",
                "pinned_version_id": str(foreign_version.id),
                "config": {
                    "config": {
                        "rule_prompt": "Updated criteria"
                    },
                    "mapping": {
                        "output": "Alternate Output",
                        "expected": "Expected Column",
                    },
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Selected version not found" in str(response.data)

        eval_metric.refresh_from_db()
        assert eval_metric.template_id == source_template.id
        assert eval_metric.pinned_version_id == pin_before
        assert eval_metric.model == model_before
        assert eval_metric.config == config_before
        assert eval_metric.config["mapping"] == mapping_before
        assert EvalTemplate.no_workspace_objects.count() == template_count_before
        assert EvalTemplateVersion.objects.count() == version_count_before
