from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.views.experiments import (
    _check_config_entries_before_write,
    _diff_and_update_configs,
)


@pytest.mark.django_db
class TestExperimentV2PromptVersionScope:
    def _setup_tenants(self):
        org_a = Organization.objects.create(name="V2 Prompt Scope Org A")
        user_a = User.objects.create_user(
            email="v2-prompt-scope-a@example.com",
            password="testpassword123",
            name="V2 Scope User A",
            organization=org_a,
        )
        ws_a_default = Workspace.objects.create(
            name="Default WS A",
            organization=org_a,
            is_default=True,
            created_by=user_a,
        )
        ws_a_private = Workspace.objects.create(
            name="Private WS A",
            organization=org_a,
            is_default=False,
            created_by=user_a,
        )

        org_b = Organization.objects.create(name="V2 Prompt Scope Org B")
        user_b = User.objects.create_user(
            email="v2-prompt-scope-b@example.com",
            password="testpassword123",
            name="V2 Scope User B",
            organization=org_b,
        )
        ws_b_default = Workspace.objects.create(
            name="Default WS B",
            organization=org_b,
            is_default=True,
            created_by=user_b,
        )
        return org_a, user_a, ws_a_default, ws_a_private, org_b, user_b, ws_b_default

    def _make_prompt_version(self, name, organization, workspace, version="v1"):
        template = PromptTemplate.objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
        )
        pv = PromptVersion.objects.create(
            original_template=template,
            template_version=version,
            is_default=True,
            is_draft=False,
            prompt_config_snapshot=[
                {
                    "model_configuration": {"model_name": "gpt-4o-mini"},
                    "messages": [{"role": "user", "content": "hi"}],
                }
            ],
        )
        return template, pv

    def test_create_v2_experiment_rejects_prompt_version_from_other_workspace(self):
        from conftest import WorkspaceAwareAPIClient

        org_a, user_a, ws_a_default, ws_a_private, org_b, _, ws_b_default = (
            self._setup_tenants()
        )
        dataset_a = Dataset.objects.create(
            name="V2 Scope Dataset A",
            organization=org_a,
            workspace=ws_a_default,
            source=DatasetSourceChoices.BUILD.value,
        )
        col_a = Column.objects.create(
            name="input",
            dataset=dataset_a,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        dataset_a.column_order = [str(col_a.id)]
        dataset_a.save(update_fields=["column_order"])

        eval_tpl = EvalTemplate.objects.create(
            name="V2 Scope Eval Template",
            organization=org_a,
            workspace=ws_a_default,
            criteria="Evaluate {{output}}",
            model="gpt-4o-mini",
        )
        other_ws_tpl, other_ws_pv = self._make_prompt_version(
            "Other WS Prompt", org_a, ws_a_private
        )
        other_org_tpl, other_org_pv = self._make_prompt_version(
            "Other Org Prompt", org_b, ws_b_default
        )

        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user_a)
        client.set_workspace(ws_a_default)
        try:
            with (
                patch("model_hub.views.experiment_runner.ExperimentRunner"),
                patch("tfc.temporal.experiments.start_experiment_v2_workflow"),
            ):
                for tpl, pv in [
                    (other_ws_tpl, other_ws_pv),
                    (other_org_tpl, other_org_pv),
                ]:
                    resp = client.post(
                        "/model-hub/experiments/v2/",
                        {
                            "name": f"Scoped Exp {tpl.name}",
                            "dataset_id": str(dataset_a.id),
                            "experiment_type": "llm",
                            "user_eval_metrics": [
                                {
                                    "template_id": str(eval_tpl.id),
                                    "name": "scoped-eval",
                                    "config": {"mapping": {"output": "output_column"}},
                                }
                            ],
                            "prompt_config": [
                                {
                                    "name": "entry-1",
                                    "prompt_id": str(tpl.id),
                                    "prompt_version": str(pv.id),
                                    "model": "gpt-4o-mini",
                                }
                            ],
                        },
                        format="json",
                    )
                    assert resp.status_code == status.HTTP_400_BAD_REQUEST
                    assert "not found" in resp.content.decode().lower()
        finally:
            client.stop_workspace_injection()

    def test_update_helpers_reject_prompt_from_other_workspace_or_mismatched_template(
        self,
    ):
        org_a, user_a, ws_a_default, ws_a_private, _, _, _ = self._setup_tenants()
        dataset_a = Dataset.objects.create(
            name="V2 Update Dataset A",
            organization=org_a,
            workspace=ws_a_default,
            source=DatasetSourceChoices.BUILD.value,
        )
        snapshot_a = Dataset.objects.create(
            name="V2 Update Snapshot A",
            organization=org_a,
            workspace=ws_a_default,
            source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
        )
        experiment = ExperimentsTable.objects.create(
            name="V2 Update Scope Experiment",
            dataset=dataset_a,
            snapshot_dataset=snapshot_a,
            experiment_type="llm",
            user=user_a,
        )

        same_ws_tpl, _ = self._make_prompt_version(
            "Same WS Prompt", org_a, ws_a_default
        )
        other_ws_tpl, other_ws_pv = self._make_prompt_version(
            "Private WS Prompt", org_a, ws_a_private
        )
        same_ws_other_tpl, same_ws_other_pv = self._make_prompt_version(
            "Second Same WS Prompt", org_a, ws_a_default
        )

        with pytest.raises(ValueError, match="not found"):
            _check_config_entries_before_write(
                experiment,
                [
                    {
                        "name": "other-ws",
                        "prompt_id": str(other_ws_tpl.id),
                        "prompt_version": str(other_ws_pv.id),
                        "models": ["gpt-4o-mini"],
                    }
                ],
                org_a,
                workspace=ws_a_default,
            )

        with pytest.raises(ValueError, match="not found"):
            _check_config_entries_before_write(
                experiment,
                [
                    {
                        "name": "mismatched-version",
                        "prompt_id": str(same_ws_tpl.id),
                        "prompt_version": str(same_ws_other_pv.id),
                        "models": ["gpt-4o-mini"],
                    }
                ],
                org_a,
                workspace=ws_a_default,
            )

        with pytest.raises(ValueError, match="not found"):
            _diff_and_update_configs(
                experiment,
                [
                    {
                        "name": "other-ws-diff",
                        "prompt_id": str(other_ws_tpl.id),
                        "prompt_version": str(other_ws_pv.id),
                        "models": ["gpt-4o-mini"],
                    }
                ],
                org_a,
                workspace=ws_a_default,
            )
