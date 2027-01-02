import pytest

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.services.optimization_service import (
    ServiceError,
    create_optimization_run,
)
from tfc.capabilities.tests.optimization_fixtures import (
    optimization_license as optimization_license,
)


@pytest.mark.django_db
class TestDatasetOptimizationColumnScope:
    def _create_tenant(self, suffix: str):
        org = Organization.objects.create(name=f"Opt Scope Org {suffix}")
        user = User.objects.create_user(
            email=f"opt-scope-{suffix}@example.com",
            password="testpassword123",
            name=f"Opt Scope User {suffix}",
            organization=org,
        )
        default_ws = Workspace.objects.create(
            name=f"Default WS {suffix}",
            organization=org,
            is_default=True,
            created_by=user,
        )
        isolated_ws = Workspace.objects.create(
            name=f"Isolated WS {suffix}",
            organization=org,
            is_default=False,
            created_by=user,
        )
        return org, user, default_ws, isolated_ws

    def test_prompt_column_reference_resolution_stays_within_dataset_and_tenant(self):
        org_a, _, ws_a_default, ws_a_other = self._create_tenant("a")
        org_b, _, ws_b_default, _ = self._create_tenant("b")

        dataset_a = Dataset.objects.create(
            name="Dataset A",
            organization=org_a,
            workspace=ws_a_default,
        )
        col_same = Column.objects.create(
            name="customer_query",
            dataset=dataset_a,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        col_deleted = Column.objects.create(
            name="deleted_col",
            dataset=dataset_a,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            deleted=True,
        )

        dataset_other_ws = Dataset.objects.create(
            name="Dataset Other WS",
            organization=org_a,
            workspace=ws_a_other,
        )
        col_other_ws = Column.objects.create(
            name="other_ws_secret",
            dataset=dataset_other_ws,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        dataset_other_org = Dataset.objects.create(
            name="Dataset Other Org",
            organization=org_b,
            workspace=ws_b_default,
        )
        col_other_org = Column.objects.create(
            name="other_org_secret",
            dataset=dataset_other_org,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        prompt = (
            f"Same: {{{{{col_same.id}}}}} | "
            f"OtherWS: {{{{{col_other_ws.id}}}}} | "
            f"OtherOrg: {{{{{col_other_org.id}}}}} | "
            f"Deleted: {{{{{col_deleted.id}}}}}"
        )

        from tfc.temporal.dataset_optimization.activities import (
            _resolve_prompt_column_references,
        )

        resolved = _resolve_prompt_column_references(prompt, dataset_a)

        assert "{{customer_query}}" in resolved
        assert "other_ws_secret" not in resolved
        assert f"{{{{{col_other_ws.id}}}}}" in resolved
        assert "other_org_secret" not in resolved
        assert f"{{{{{col_other_org.id}}}}}" in resolved
        assert "deleted_col" not in resolved
        assert f"{{{{{col_deleted.id}}}}}" in resolved

    @pytest.mark.usefixtures("optimization_license")
    def test_optimization_service_scopes_column_to_org_and_workspace(self):
        org_a, _, ws_a_default, ws_a_other = self._create_tenant("svc-a")
        org_b, _, ws_b_default, _ = self._create_tenant("svc-b")

        dataset_a = Dataset.objects.create(
            name="Svc Dataset A",
            organization=org_a,
            workspace=ws_a_default,
        )
        col_a = Column.objects.create(
            name="svc_col_a",
            dataset=dataset_a,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        dataset_other_ws = Dataset.objects.create(
            name="Svc Dataset Other WS",
            organization=org_a,
            workspace=ws_a_other,
        )
        col_other_ws = Column.objects.create(
            name="svc_col_other_ws",
            dataset=dataset_other_ws,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        dataset_other_org = Dataset.objects.create(
            name="Svc Dataset Other Org",
            organization=org_b,
            workspace=ws_b_default,
        )
        col_other_org = Column.objects.create(
            name="svc_col_other_org",
            dataset=dataset_other_org,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        other_org_res = create_optimization_run(
            name="Cross Org Run",
            column_id=col_other_org.id,
            algorithm="metaprompt",
            algorithm_config={},
            organization=org_a,
            workspace=ws_a_default,
        )
        assert isinstance(other_org_res, ServiceError)
        assert other_org_res.code == "NOT_FOUND"

        other_ws_res = create_optimization_run(
            name="Cross WS Run",
            column_id=col_other_ws.id,
            algorithm="metaprompt",
            algorithm_config={},
            organization=org_a,
            workspace=ws_a_default,
        )
        assert isinstance(other_ws_res, ServiceError)
        assert other_ws_res.code == "NOT_FOUND"

        same_scope_res = create_optimization_run(
            name="Same Scope Run",
            column_id=col_a.id,
            algorithm="metaprompt",
            algorithm_config={},
            organization=org_a,
            workspace=ws_a_default,
        )
        assert isinstance(same_scope_res, dict)
        assert same_scope_res["dataset_name"] == "Svc Dataset A"
