"""Regression tests for experiment detail template readability and experiment dataset column scoping."""

import uuid
from contextlib import contextmanager

import pytest
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.test import APIRequestFactory

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import DataTypeChoices, OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.serializers.experiments import ExperimentDetailV2Serializer
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import restored_workspace_context


def _make_org_and_user(suffix: str, *, is_default_ws: bool = True):
    org = Organization.objects.create(name=f"Scope Org {suffix}")
    user = User.objects.create_user(
        email=f"scope-{suffix}-{uuid.uuid4().hex[:6]}@example.com",
        password="test-password-123!",
        organization=org,
        role=OrganizationRoles.ADMIN,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name=f"WS {suffix}",
        organization=org,
        is_default=is_default_ws,
        created_by=user,
    )
    OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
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
def _auth_client(user, org, ws):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(ws)
    client.credentials(
        HTTP_X_ORGANIZATION_ID=str(org.id),
        HTTP_X_WORKSPACE_ID=str(ws.id),
    )
    try:
        yield client
    finally:
        client.stop_workspace_injection()


@pytest.mark.django_db
class TestExperimentDetailTemplateDescriptionsScoping:
    """DatasetExperimentsView and ExperimentDetailV2Serializer expose only readable templates."""

    def test_experiment_details_omit_unreadable_template_descriptions(self):
        org_a, ws_a, user_a = _make_org_and_user("a", is_default_ws=False)
        ws_a2 = Workspace.objects.create(
            name="WS A2", organization=org_a, is_default=False, created_by=user_a
        )
        org_b, ws_b, _user_b = _make_org_and_user("b", is_default_ws=False)

        dataset = Dataset.no_workspace_objects.create(
            name="Exp Scope Dataset",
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
            name="Exp Template Scope",
            dataset=dataset,
            column=col,
            user=user_a,
        )

        sys_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"sys_tpl_{uuid.uuid4().hex[:6]}",
            description="Built-in system description",
            owner=OwnerChoices.SYSTEM.value,
            organization=None,
            workspace=None,
        )
        own_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"own_tpl_{uuid.uuid4().hex[:6]}",
            description="Same workspace description",
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a,
        )
        other_ws_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"other_ws_tpl_{uuid.uuid4().hex[:6]}",
            description="Other workspace secret description",
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a2,
        )
        foreign_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"foreign_tpl_{uuid.uuid4().hex[:6]}",
            description="Foreign org secret description",
            owner=OwnerChoices.USER.value,
            organization=org_b,
            workspace=ws_b,
        )

        m_sys = UserEvalMetric.no_workspace_objects.create(
            name="sys_metric",
            template=sys_tpl,
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        m_own = UserEvalMetric.no_workspace_objects.create(
            name="own_metric",
            template=own_tpl,
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        m_other_ws = UserEvalMetric.no_workspace_objects.create(
            name="other_ws_metric",
            template=other_ws_tpl,
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        m_foreign = UserEvalMetric.no_workspace_objects.create(
            name="foreign_metric",
            template=foreign_tpl,
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        experiment.user_eval_template_ids.add(m_sys, m_own, m_other_ws, m_foreign)

        with (
            restored_workspace_context(workspace=ws_a, organization=org_a, user=user_a),
            _auth_client(user_a, org_a, ws_a) as client,
        ):
            resp = client.get(
                f"/model-hub/experiments/{experiment.id}/?column_config_only=false"
            )
        assert resp.status_code == status.HTTP_200_OK
        descriptions = resp.json()["result"]["metadata"]["description"]

        assert descriptions[str(m_sys.id)] == "Built-in system description"
        assert descriptions[str(m_own.id)] == "Same workspace description"
        assert str(m_other_ws.id) not in descriptions
        assert str(m_foreign.id) not in descriptions

        # ExperimentDetailV2Serializer also withholds unreadable template details.
        req = APIRequestFactory().get("/")
        req.user = user_a
        req.organization = org_a
        req.workspace = ws_a
        serialized = ExperimentDetailV2Serializer(
            experiment, context={"request": req}
        ).data
        by_id = {
            m["id"]: m["template_details"] for m in serialized["user_eval_metrics"]
        }
        assert by_id[str(m_sys.id)]["description"] == "Built-in system description"
        assert by_id[str(m_own.id)]["description"] == "Same workspace description"
        assert by_id[str(m_other_ws.id)] is None
        assert by_id[str(m_foreign.id)] is None

        # Workspace-scoped system rows (owner=system, organization=None, workspace=ws_a2)
        # must not leak across workspaces.
        scoped_sys_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"scoped_sys_tpl_{uuid.uuid4().hex[:6]}",
            description="Scoped system secret description",
            owner=OwnerChoices.SYSTEM.value,
            organization=None,
            workspace=ws_a2,
        )
        m_scoped_sys = UserEvalMetric.no_workspace_objects.create(
            name="scoped_sys_metric",
            template=scoped_sys_tpl,
            organization=org_a,
            workspace=ws_a,
            dataset=dataset,
            user=user_a,
        )
        experiment.user_eval_template_ids.add(m_scoped_sys)
        with restored_workspace_context(
            workspace=ws_a, organization=org_a, user=user_a
        ):
            resp2 = client.get(
                f"/model-hub/experiments/{experiment.id}/?column_config_only=false"
            )
        assert resp2.status_code == status.HTTP_200_OK
        assert (
            str(m_scoped_sys.id)
            not in resp2.json()["result"]["metadata"]["description"]
        )

        # Serializer ignores ambient workspace when request.workspace is None and
        # rejects workspaces from a different organization.
        req_mismatch = APIRequestFactory().get("/")
        req_mismatch.user = user_a
        req_mismatch.organization = org_a
        req_mismatch.workspace = ws_b
        # The full payload refuses a request that cannot see the dataset (the
        # runs fields raise NotFound); the metrics field itself must still
        # withhold every template the request cannot read.
        mismatch_by_id = {
            m["id"]: m["template_details"]
            for m in ExperimentDetailV2Serializer(
                experiment, context={"request": req_mismatch}
            ).get_user_eval_metrics(experiment)
        }
        assert mismatch_by_id[str(m_own.id)] is None
        assert mismatch_by_id[str(m_scoped_sys.id)] is None
        with pytest.raises(NotFound):
            _ = ExperimentDetailV2Serializer(
                experiment, context={"request": req_mismatch}
            ).data

        non_global_user = User.objects.create_user(
            email=f"non-global-{uuid.uuid4().hex[:6]}@example.com",
            password="test-password-123!",
            organization=org_a,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            is_active=True,
        )
        OrganizationMembership.objects.create(
            user=non_global_user,
            organization=org_a,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
        req_no_ws = APIRequestFactory().get("/")
        req_no_ws.user = non_global_user
        req_no_ws.organization = org_a
        req_no_ws.workspace = None
        with restored_workspace_context(
            workspace=ws_a, organization=org_a, user=user_a
        ):
            no_ws_by_id = {
                m["id"]: m["template_details"]
                for m in ExperimentDetailV2Serializer(
                    experiment, context={"request": req_no_ws}
                ).get_user_eval_metrics(experiment)
            }
        assert no_ws_by_id[str(m_own.id)] is None
        assert (
            no_ws_by_id[str(m_sys.id)]["description"] == "Built-in system description"
        )


@pytest.mark.django_db
class TestExperimentDatasetColumnDetailScoping:
    """GetColumnDetailView scopes experiment datasets to caller org and workspace."""

    def test_experiment_dataset_columns_scoped_to_caller_org_and_workspace(self):
        org_a, ws_a, user_a = _make_org_and_user("col_a", is_default_ws=False)
        ws_a2 = Workspace.objects.create(
            name="WS Col A2", organization=org_a, is_default=False, created_by=user_a
        )
        WorkspaceMembership.objects.create(
            user=user_a,
            workspace=ws_a2,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
        )
        org_b, ws_b, user_b = _make_org_and_user("col_b", is_default_ws=False)

        dataset_a = Dataset.no_workspace_objects.create(
            name="Org A Dataset",
            organization=org_a,
            workspace=ws_a,
            user=user_a,
        )
        col_a = Column.no_workspace_objects.create(
            name="org_a_secret_col",
            dataset=dataset_a,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        exp_a = ExperimentsTable.no_workspace_objects.create(
            name="Org A Experiment",
            dataset=dataset_a,
            column=col_a,
            user=user_a,
        )
        edt_a = ExperimentDatasetTable.no_workspace_objects.create(
            name="Org A Exp Dataset",
            experiment=exp_a,
        )
        edt_col = Column.no_workspace_objects.create(
            name="org_a_output_col",
            dataset=dataset_a,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        edt_a.columns.add(edt_col)
        exp_a.experiments_datasets.add(edt_a)

        # Same org + same workspace caller succeeds.
        with (
            restored_workspace_context(workspace=ws_a, organization=org_a, user=user_a),
            _auth_client(user_a, org_a, ws_a) as client_a,
        ):
            resp_ok = client_a.get(f"/model-hub/dataset/columns/{edt_a.id}/")
        assert resp_ok.status_code == status.HTTP_200_OK
        col_names = {c["name"] for c in resp_ok.json()["result"]["columns"]}
        assert "org_a_output_col" in col_names
        assert "org_a_secret_col" in col_names

        # Foreign-org caller is refused with Dataset Not Found.
        with (
            restored_workspace_context(workspace=ws_b, organization=org_b, user=user_b),
            _auth_client(user_b, org_b, ws_b) as client_b,
        ):
            resp_foreign = client_b.get(f"/model-hub/dataset/columns/{edt_a.id}/")
        assert resp_foreign.status_code == status.HTTP_400_BAD_REQUEST
        assert "org_a_output_col" not in resp_foreign.content.decode()
        assert "org_a_secret_col" not in resp_foreign.content.decode()

        # Same-org, different-workspace caller is refused with Dataset Not Found.
        with (
            restored_workspace_context(
                workspace=ws_a2, organization=org_a, user=user_a
            ),
            _auth_client(user_a, org_a, ws_a2) as client_a2,
        ):
            resp_other_ws = client_a2.get(f"/model-hub/dataset/columns/{edt_a.id}/")
        assert resp_other_ws.status_code == status.HTTP_400_BAD_REQUEST
        assert "org_a_output_col" not in resp_other_ws.content.decode()
        assert "org_a_secret_col" not in resp_other_ws.content.decode()
