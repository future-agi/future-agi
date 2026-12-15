"""Bindings must clear their version pin whenever they move to another template.

Covers both writers that change a UserEvalMetric's template:
1. EditAndRunUserEvalView with save_as_template=True (no config, equal-snapshot
   config, and requests echoing the old pinned_version_id).
2. Experiment evaluation edit (_diff_and_update_evals / PUT experiments/v2)
   moving an existing binding to a different template.

Also pins unchanged behavior when the template stays the same (experiment edit
keeping its template; column edit without save_as_template).
"""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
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
from model_hub.models.experiments import ExperimentsTable
from model_hub.services.eval_version_pinning import maybe_pin_new_version
from tfc.middleware.workspace_context import set_workspace_context

pytestmark = [pytest.mark.django_db]


@pytest.fixture
def organization(db):
    return Organization.objects.create(name="Pin Move Test Org")


@pytest.fixture
def user(db, organization):
    return User.objects.create_user(
        email="pin-move@example.com",
        password="testpassword123",
        name="Pin Move User",
        organization=organization,
    )


@pytest.fixture
def workspace(db, organization, user):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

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
        name="Pin Move Dataset",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    ds.column_order = []
    ds.save()
    return ds


@pytest.fixture
def output_column(db, dataset):
    col = Column.objects.create(
        name="Output Column",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order.append(str(col.id))
    dataset.save()
    return col


@pytest.fixture
def source_template(db, organization, workspace):
    return EvalTemplate.objects.create(
        name="source-eval-template",
        description="Original template",
        eval_id=981001,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        criteria="Check output quality",
        model="gpt-4o",
        config={
            "eval_type_id": "llm",
            "required_keys": ["output"],
            "rule_prompt": "Check output quality",
        },
    )


@pytest.fixture
def other_template(db, organization, workspace):
    return EvalTemplate.objects.create(
        name="other-eval-template",
        description="Target template",
        eval_id=981002,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        criteria="Different criteria",
        model="gpt-4o",
        config={
            "eval_type_id": "llm",
            "required_keys": ["output"],
            "rule_prompt": "Different criteria",
        },
    )


def _matching_config():
    return {
        "config": {"rule_prompt": "Check output quality"},
        "mapping": {"output": "Output Column"},
    }


@pytest.fixture
def pinned_column(
    db, dataset, output_column, source_template, organization, workspace, user
):
    metric = UserEvalMetric.objects.create(
        name="Pinned Column Eval",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=source_template,
        model="gpt-4o",
        config=_matching_config(),
        status=StatusType.COMPLETED.value,
        user=user,
    )
    maybe_pin_new_version(
        metric,
        {"model": "gpt-4o", "config": _matching_config()},
        user=user,
        organization=organization,
        workspace=workspace,
    )
    metric.save()
    assert metric.pinned_version is not None
    assert metric.pinned_version.eval_template_id == source_template.id
    return metric


@pytest.fixture
def experiment_with_pinned_metric(
    db, dataset, output_column, source_template, organization, workspace, user
):
    experiment = ExperimentsTable.objects.create(
        name="Pin Move Experiment",
        dataset=dataset,
        snapshot_dataset=dataset,
        column=output_column,
        status=StatusType.COMPLETED.value,
    )
    old_pin = EvalTemplateVersion.objects.create_version(
        eval_template=source_template,
        criteria="Check output quality",
        model="gpt-4o",
        config_snapshot={"eval_type_id": "llm", "rule_prompt": "Check output quality"},
        user=user,
        organization=organization,
        workspace=workspace,
    )
    metric = UserEvalMetric.objects.create(
        name="Experiment Pinned Eval",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=source_template,
        pinned_version=old_pin,
        model="gpt-4o",
        config={"mapping": {"output": "Output Column"}},
        status=StatusType.EXPERIMENT_EVALUATION.value,
        source_id=str(experiment.id),
        user=user,
    )
    experiment.user_eval_template_ids.add(metric)
    return experiment, metric, old_pin


def _edit_url(dataset, metric):
    return f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/"


class TestSaveAsTemplateClearsPin:
    """Save-as moves a binding to a new template and must never keep the source pin."""

    def test_save_as_template_without_config_clears_pin(
        self, auth_client, dataset, pinned_column, source_template
    ):
        old_pin_id = pinned_column.pinned_version_id
        assert old_pin_id is not None

        response = auth_client.post(
            _edit_url(dataset, pinned_column),
            {
                "name": "saved-copy-no-config",
                "save_as_template": True,
                "config": {},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        pinned_column.refresh_from_db()
        assert pinned_column.template_id != source_template.id
        assert pinned_column.template.name == "saved-copy-no-config"
        assert pinned_column.pinned_version_id is None
        assert not EvalTemplateVersion.objects.filter(
            eval_template_id=pinned_column.template_id
        ).exists()

    def test_save_as_template_with_equal_snapshot_config_does_not_keep_old_pin(
        self, auth_client, dataset, pinned_column, source_template
    ):
        old_pin_id = pinned_column.pinned_version_id
        assert old_pin_id is not None

        response = auth_client.post(
            _edit_url(dataset, pinned_column),
            {
                "name": "saved-copy-same-snapshot",
                "save_as_template": True,
                "model": "gpt-4o",
                "config": _matching_config(),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        pinned_column.refresh_from_db()
        assert pinned_column.template_id != source_template.id
        assert pinned_column.pinned_version_id != old_pin_id
        assert pinned_column.pinned_version is not None
        assert (
            pinned_column.pinned_version.eval_template_id == pinned_column.template_id
        )

    @pytest.mark.parametrize(
        "config_payload, expect_new_pin",
        [
            ({}, False),
            (_matching_config(), True),
        ],
        ids=["no-config", "equal-snapshot-config"],
    )
    def test_save_as_template_echoing_old_pinned_version_id_succeeds_without_old_pin(
        self,
        auth_client,
        dataset,
        pinned_column,
        source_template,
        config_payload,
        expect_new_pin,
    ):
        old_pin_id = pinned_column.pinned_version_id
        assert old_pin_id is not None

        response = auth_client.post(
            _edit_url(dataset, pinned_column),
            {
                "name": f"saved-copy-echo-pin-{int(expect_new_pin)}",
                "save_as_template": True,
                "model": "gpt-4o",
                "config": config_payload,
                "pinned_version_id": str(old_pin_id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        pinned_column.refresh_from_db()
        assert pinned_column.template_id != source_template.id
        assert pinned_column.pinned_version_id != old_pin_id
        if expect_new_pin:
            assert pinned_column.pinned_version is not None
            assert (
                pinned_column.pinned_version.eval_template_id
                == pinned_column.template_id
            )
        else:
            assert pinned_column.pinned_version_id is None

    def test_column_edit_without_save_as_handles_pin_as_before(
        self,
        auth_client,
        dataset,
        pinned_column,
        source_template,
        other_template,
        organization,
        workspace,
        user,
    ):
        v1_id = pinned_column.pinned_version_id
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=source_template,
            criteria="Second criteria",
            model="gpt-4o",
            config_snapshot={"eval_type_id": "llm", "rule_prompt": "Second criteria"},
            user=user,
            organization=organization,
            workspace=workspace,
        )
        foreign_version = EvalTemplateVersion.objects.create_version(
            eval_template=other_template,
            criteria="Foreign criteria",
            model="gpt-4o",
            config_snapshot={"eval_type_id": "llm", "rule_prompt": "Foreign criteria"},
            user=user,
            organization=organization,
            workspace=workspace,
        )

        # Explicit switch to another version on the same template pins it directly.
        versions_before_switch = EvalTemplateVersion.objects.filter(
            eval_template=source_template
        ).count()
        switch_resp = auth_client.post(
            _edit_url(dataset, pinned_column),
            {"config": {}, "pinned_version_id": str(v2.id)},
            format="json",
        )
        assert switch_resp.status_code == status.HTTP_200_OK, switch_resp.content
        pinned_column.refresh_from_db()
        assert pinned_column.template_id == source_template.id
        assert pinned_column.pinned_version_id == v2.id
        assert pinned_column.pinned_version.eval_template_id == source_template.id
        assert (
            EvalTemplateVersion.objects.filter(eval_template=source_template).count()
            == versions_before_switch
        )

        # Passing a version from another template without save-as is still rejected.
        foreign_resp = auth_client.post(
            _edit_url(dataset, pinned_column),
            {"config": {}, "pinned_version_id": str(foreign_version.id)},
            format="json",
        )
        assert foreign_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "Selected version not found" in str(foreign_resp.data)
        pinned_column.refresh_from_db()
        assert pinned_column.pinned_version_id == v2.id

        # Editing config without save-as creates and pins a new version on the same template.
        edit_resp = auth_client.post(
            _edit_url(dataset, pinned_column),
            {
                "model": "gpt-4o",
                "config": {
                    "config": {"rule_prompt": "Updated criteria"},
                    "mapping": {"output": "Output Column"},
                },
            },
            format="json",
        )
        assert edit_resp.status_code == status.HTTP_200_OK, edit_resp.content
        pinned_column.refresh_from_db()
        assert pinned_column.template_id == source_template.id
        assert pinned_column.pinned_version is not None
        assert pinned_column.pinned_version_id not in (v1_id, v2.id)
        assert pinned_column.pinned_version.eval_template_id == source_template.id


class TestExperimentEditPinHandling:
    """Experiment edits clear the pin when moving to another template and keep it otherwise."""

    def test_experiment_edit_moving_binding_to_another_template_clears_pin(
        self, auth_client, experiment_with_pinned_metric, other_template
    ):
        experiment, metric, old_pin = experiment_with_pinned_metric
        assert metric.pinned_version_id == old_pin.id

        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            patch(
                "tfc.temporal.experiments.start_experiment_v2_workflow",
                return_value="wf-test",
            ),
        ):
            response = auth_client.put(
                f"/model-hub/experiments/v2/{experiment.id}/",
                {
                    "user_eval_metrics": [
                        {
                            "id": str(metric.id),
                            "name": metric.name,
                            "template_id": str(other_template.id),
                            "config": {"mapping": {"output": "Output Column"}},
                            "model": "gpt-4o",
                        }
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        metric.refresh_from_db()
        assert metric.template_id == other_template.id
        assert metric.pinned_version_id is None

    def test_experiment_edit_keeping_template_keeps_pin(
        self,
        auth_client,
        experiment_with_pinned_metric,
        source_template,
        organization,
        user,
        workspace,
    ):
        from model_hub.views.experiments import _diff_and_update_evals

        experiment, metric, old_pin = experiment_with_pinned_metric

        # HTTP path (UUIDField parses template_id to UUID) with other fields changed.
        # Under V2's experiment_eval_pins contract, an update replaces the eval entry,
        # so preserving an explicit pin sends pinned_version_id (or config.version_pin).
        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            patch(
                "tfc.temporal.experiments.start_experiment_v2_workflow",
                return_value="wf-test",
            ),
        ):
            response = auth_client.put(
                f"/model-hub/experiments/v2/{experiment.id}/",
                {
                    "user_eval_metrics": [
                        {
                            "id": str(metric.id),
                            "name": "Renamed Same Template",
                            "template_id": str(source_template.id),
                            "config": {"mapping": {"output": "Output Column"}},
                            "model": "gpt-4.1",
                            "pinned_version_id": str(old_pin.id),
                        }
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        metric.refresh_from_db()
        assert metric.template_id == source_template.id
        assert metric.name == "Renamed Same Template"
        assert metric.pinned_version_id == old_pin.id

        # Direct caller passing string template_id and config.version_pin also keeps pin.
        with patch("model_hub.views.experiment_runner.ExperimentRunner"):
            rerun_ids = _diff_and_update_evals(
                experiment=experiment,
                new_eval_entries=[
                    {
                        "id": str(metric.id),
                        "name": "Renamed Via Direct String Id",
                        "template_id": str(source_template.id),
                        "config": {
                            "mapping": {"output": "Output Column"},
                            "version_pin": f"v{old_pin.version_number}",
                        },
                        "model": "gpt-4o",
                    }
                ],
                organization=organization,
                user=user,
                workspace=workspace,
            )

        assert rerun_ids == [str(metric.id)]
        metric.refresh_from_db()
        assert metric.template_id == source_template.id
        assert metric.name == "Renamed Via Direct String Id"
        assert metric.pinned_version_id == old_pin.id
