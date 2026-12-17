"""Regression tests for experiment detail and column-config evaluator template visibility."""

import uuid
from contextlib import contextmanager

import pytest
from django.urls import reverse
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import DataTypeChoices, OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_org_and_user(
    suffix: str,
    *,
    is_default_ws: bool = False,
    org_role: str = OrganizationRoles.ADMIN,
    org_level: int = Level.ADMIN,
):
    org = Organization.objects.create(name=f"EvalVis Org {suffix}")
    user = User.objects.create_user(
        email=f"evalvis-{suffix}-{uuid.uuid4().hex[:6]}@example.com",
        password="test-password-123!",
        organization=org,
        role=org_role,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name=f"EvalVis WS {suffix}",
        organization=org,
        is_default=is_default_ws,
        created_by=user,
    )
    OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=user,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    return org, ws, user


@contextmanager
def _auth_client(user, org, ws=None):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    if ws is not None:
        client.set_workspace(ws)
        client.credentials(
            HTTP_X_ORGANIZATION_ID=str(org.id),
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )
    else:
        client.credentials(HTTP_X_ORGANIZATION_ID=str(org.id))
    try:
        yield client
    finally:
        client.stop_workspace_injection()


@pytest.mark.django_db
class TestExperimentDetailAndColumnConfigVisibility:
    """Experiment detail and column config omit private evaluator config outside scope."""

    def test_v2_detail_hides_template_details_and_metric_config_outside_scope(self):
        org_a, ws_a, user_a = _make_org_and_user("a")
        ws_a2 = Workspace.objects.create(
            name="EvalVis WS A2",
            organization=org_a,
            is_default=False,
            created_by=user_a,
        )
        org_b, ws_b, _user_b = _make_org_and_user("b")

        dataset = Dataset.no_workspace_objects.create(
            name="EvalVis Dataset",
            organization=org_a,
            workspace=ws_a,
            user=user_a,
        )
        col = Column.no_workspace_objects.create(
            name="input",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        experiment = ExperimentsTable.no_workspace_objects.create(
            name="EvalVis Experiment",
            dataset=dataset,
            column=col,
            user=user_a,
        )

        sys_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"sys_tpl_{uuid.uuid4().hex[:6]}",
            description="Built-in description",
            criteria="Built-in criteria marker",
            config={"eval_type_id": "SystemEval", "rule": "builtin-marker"},
            owner=OwnerChoices.SYSTEM.value,
            organization=None,
            workspace=None,
        )
        own_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"own_tpl_{uuid.uuid4().hex[:6]}",
            description="Own workspace description",
            criteria="Own workspace criteria marker",
            config={"eval_type_id": "CustomEval", "rule": "own-ws-marker"},
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a,
        )
        other_ws_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"other_ws_tpl_{uuid.uuid4().hex[:6]}",
            description="Sibling workspace private description",
            criteria="Sibling workspace criteria marker",
            config={"eval_type_id": "CustomEval", "rule": "sibling-ws-marker"},
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a2,
        )
        foreign_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"foreign_tpl_{uuid.uuid4().hex[:6]}",
            description="Foreign org private description",
            criteria="Foreign org criteria marker",
            config={"eval_type_id": "CustomEval", "rule": "foreign-org-marker"},
            owner=OwnerChoices.USER.value,
            organization=org_b,
            workspace=ws_b,
        )

        m_sys = UserEvalMetric.no_workspace_objects.create(
            name="sys_metric",
            template=sys_tpl,
            config={"mapping": {"text": str(col.id)}, "rule": "builtin-metric"},
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        m_own = UserEvalMetric.no_workspace_objects.create(
            name="own_metric",
            template=own_tpl,
            config={"mapping": {"text": str(col.id)}, "rule": "own-metric"},
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        m_other_ws = UserEvalMetric.no_workspace_objects.create(
            name="other_ws_metric",
            template=other_ws_tpl,
            config={"mapping": {"text": str(col.id)}, "rule": "sibling-metric"},
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        m_foreign = UserEvalMetric.no_workspace_objects.create(
            name="foreign_metric",
            template=foreign_tpl,
            config={"mapping": {"text": str(col.id)}, "rule": "foreign-metric"},
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        experiment.user_eval_template_ids.set([m_sys, m_own, m_other_ws, m_foreign])

        url = reverse("experiments-v2-detail", kwargs={"experiment_id": experiment.id})
        with _auth_client(user_a, org_a, ws_a) as client:
            response = client.get(url)

        assert response.status_code == status.HTTP_200_OK
        metrics_by_id = {
            item["id"]: item for item in response.json()["result"]["user_eval_metrics"]
        }

        assert metrics_by_id[str(m_sys.id)]["template_details"] is not None
        assert (
            metrics_by_id[str(m_sys.id)]["template_details"]["criteria"]
            == "Built-in criteria marker"
        )
        assert metrics_by_id[str(m_sys.id)]["config"]["rule"] == "builtin-metric"

        assert metrics_by_id[str(m_own.id)]["template_details"] is not None
        assert (
            metrics_by_id[str(m_own.id)]["template_details"]["criteria"]
            == "Own workspace criteria marker"
        )
        assert metrics_by_id[str(m_own.id)]["config"]["rule"] == "own-metric"

        assert metrics_by_id[str(m_other_ws.id)]["template_details"] is None
        assert metrics_by_id[str(m_other_ws.id)]["config"] is None

        assert metrics_by_id[str(m_foreign.id)]["template_details"] is None
        assert metrics_by_id[str(m_foreign.id)]["config"] is None

    def test_column_config_redacts_unreadable_evaluation_templates(self):
        org_a, ws_a, user_a = _make_org_and_user("ca")
        ws_a2 = Workspace.objects.create(
            name="ColConfig WS A2",
            organization=org_a,
            is_default=False,
            created_by=user_a,
        )
        org_b, ws_b, _user_b = _make_org_and_user("cb")

        dataset = Dataset.no_workspace_objects.create(
            name="ColConfig Dataset",
            organization=org_a,
            workspace=ws_a,
            user=user_a,
        )
        own_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"col_own_tpl_{uuid.uuid4().hex[:6]}",
            description="Readable template description",
            config={"rule": "readable-config"},
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a,
        )
        sibling_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"col_sibling_tpl_{uuid.uuid4().hex[:6]}",
            description="Sibling workspace private description",
            config={"rule": "sibling-private-config"},
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a2,
        )
        foreign_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"col_foreign_tpl_{uuid.uuid4().hex[:6]}",
            description="Foreign private description",
            config={"rule": "foreign-private-config"},
            owner=OwnerChoices.USER.value,
            organization=org_b,
            workspace=ws_b,
        )
        own_metric = UserEvalMetric.no_workspace_objects.create(
            name="own_col_metric",
            template=own_tpl,
            config={"rule": "own-metric-config"},
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        sibling_metric = UserEvalMetric.no_workspace_objects.create(
            name="sibling_col_metric",
            template=sibling_tpl,
            config={"rule": "sibling-metric-config"},
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        foreign_metric = UserEvalMetric.no_workspace_objects.create(
            name="foreign_col_metric",
            template=foreign_tpl,
            config={"rule": "foreign-metric-config"},
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )

        own_eval_col = Column.no_workspace_objects.create(
            name="own_eval_col",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(own_metric.id),
        )
        sibling_eval_col = Column.no_workspace_objects.create(
            name="sibling_eval_col",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(sibling_metric.id),
        )
        foreign_eval_col = Column.no_workspace_objects.create(
            name="foreign_eval_col",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(foreign_metric.id),
        )

        with _auth_client(user_a, org_a, ws_a) as client:
            own_resp = client.get(
                reverse("column-config", kwargs={"column_id": own_eval_col.id})
            )
            sibling_resp = client.get(
                reverse("column-config", kwargs={"column_id": sibling_eval_col.id})
            )
            foreign_resp = client.get(
                reverse("column-config", kwargs={"column_id": foreign_eval_col.id})
            )

        assert own_resp.status_code == status.HTTP_200_OK
        own_data = own_resp.json()["result"]
        assert own_data["description"] == "Readable template description"
        assert own_data["template_config"] == {"rule": "readable-config"}
        assert own_data["config"] == {"rule": "own-metric-config"}

        assert sibling_resp.status_code == status.HTTP_200_OK
        sibling_data = sibling_resp.json()["result"]
        assert sibling_data["description"] is None
        assert "template_config" not in sibling_data
        assert "config" not in sibling_data

        assert foreign_resp.status_code == status.HTTP_200_OK
        foreign_data = foreign_resp.json()["result"]
        assert foreign_data["description"] is None
        assert "template_config" not in foreign_data
        assert "config" not in foreign_data
