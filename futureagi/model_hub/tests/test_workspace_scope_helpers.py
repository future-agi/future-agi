"""Tests for ported workspace_scope helpers (cells, eval picker, KB, secrets, ACL)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.legacy_org_helpers import org_with_workspace
from model_hub.models.api_key import SecretModel
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.dataset_share import DatasetAccessRecord
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    KnowledgeBaseFile,
    Row,
)
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.utils import workspace_scope
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context


def _create_member(email: str, org, ws, *, level=Level.MEMBER):
    user = User.objects.create(
        email=email,
        organization=org,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=org, level=level, is_active=True
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user, workspace=ws, level=level, is_active=True
    )
    return user


@pytest.fixture(autouse=True)
def _clean_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.mark.django_db
class TestPortedWorkspaceScopeHelpers:
    def test_explicit_and_eval_picker_workspace_filters(self):
        org_a, ws_default = org_with_workspace("Picker Scope Org")
        ws_custom = Workspace.no_workspace_objects.create(
            name="Custom WS",
            organization=org_a,
            is_default=False,
            is_active=True,
        )
        member = _create_member("picker-member@example.com", org_a, ws_custom)

        ds_custom = Dataset.no_workspace_objects.create(
            name="DS Custom", organization=org_a, workspace=ws_custom
        )
        ds_default = Dataset.no_workspace_objects.create(
            name="DS Default", organization=org_a, workspace=ws_default
        )
        template = EvalTemplate.no_workspace_objects.create(
            name="Picker Tpl",
            organization=org_a,
            workspace=ws_custom,
            config={},
            criteria="check",
            eval_type="code",
        )
        metric_custom = UserEvalMetric.no_workspace_objects.create(
            name="Metric Custom",
            organization=org_a,
            workspace=ws_custom,
            template=template,
            dataset=ds_custom,
            config={},
        )
        metric_null = UserEvalMetric.no_workspace_objects.create(
            name="Metric Null",
            organization=org_a,
            workspace=None,
            template=template,
            dataset=ds_custom,
            config={},
        )
        metric_default = UserEvalMetric.no_workspace_objects.create(
            name="Metric Default",
            organization=org_a,
            workspace=ws_default,
            template=template,
            dataset=ds_default,
            config={},
        )

        req = SimpleNamespace(user=member, organization=org_a, workspace=ws_custom)
        picker_ids = set(
            UserEvalMetric.no_workspace_objects.filter(
                workspace_scope.eval_picker_workspace_filter(req),
                organization=org_a,
            ).values_list("id", flat=True)
        )
        assert picker_ids == {metric_custom.id, metric_null.id}
        assert metric_default.id not in picker_ids

        # Authenticated empty scope matches nothing for both explicit and eval_picker filters
        with patch.object(
            workspace_scope, "workspace_scope_is_empty", return_value=True
        ):
            assert (
                UserEvalMetric.no_workspace_objects.filter(
                    workspace_scope.explicit_workspace_filter(ws_default)
                ).count()
                == 0
            )
            assert (
                UserEvalMetric.no_workspace_objects.filter(
                    workspace_scope.eval_picker_workspace_filter(req)
                ).count()
                == 0
            )

    def test_scoped_cell_queryset_enforces_row_column_and_dataset_tenancy(self):
        org_a, ws_a = org_with_workspace("Cell Scope Org A")
        org_b, ws_b = org_with_workspace("Cell Scope Org B")
        user_a = _create_member("cell-user-a@example.com", org_a, ws_a)

        ds_a = Dataset.no_workspace_objects.create(
            name="DS A", organization=org_a, workspace=ws_a
        )
        ds_a2 = Dataset.no_workspace_objects.create(
            name="DS A2", organization=org_a, workspace=ws_a
        )
        ds_b = Dataset.no_workspace_objects.create(
            name="DS B", organization=org_b, workspace=ws_b
        )

        col_a = Column.no_workspace_objects.create(
            name="c1",
            dataset=ds_a,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        col_b = Column.no_workspace_objects.create(
            name="c1",
            dataset=ds_b,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        row_a = Row.no_workspace_objects.create(dataset=ds_a, order=1)
        row_b = Row.no_workspace_objects.create(dataset=ds_b, order=1)

        good_cell = Cell.no_workspace_objects.create(
            column=col_a, row=row_a, dataset=ds_a, value="ok"
        )
        null_ds_cell = Cell.no_workspace_objects.create(
            column=col_a, row=row_a, dataset=None, value="ok-null-ds"
        )
        mismatched_cell = Cell.no_workspace_objects.create(
            column=col_a, row=row_a, dataset=ds_a2, value="mismatch"
        )
        foreign_cell = Cell.no_workspace_objects.create(
            column=col_b, row=row_b, dataset=ds_b, value="foreign"
        )

        req = SimpleNamespace(user=user_a, organization=org_a, workspace=ws_a)
        visible_ids = set(
            workspace_scope.scoped_cell_queryset(req).values_list("id", flat=True)
        )
        assert visible_ids == {good_cell.id, null_ds_cell.id}
        assert mismatched_cell.id not in visible_ids
        assert foreign_cell.id not in visible_ids

        # Missing organization returns empty queryset
        assert (
            workspace_scope.scoped_cell_queryset(
                SimpleNamespace(user=user_a, organization=None, workspace=ws_a)
            ).count()
            == 0
        )

    def test_knowledge_base_and_organization_secret_key_helpers(self):
        org_a, ws_a = org_with_workspace("KB Scope Org A")
        org_b, ws_b = org_with_workspace("KB Scope Org B")
        user_a = _create_member("kb-user-a@example.com", org_a, ws_a)

        kb_a = KnowledgeBaseFile.no_workspace_objects.create(
            name="kb-a.pdf", organization=org_a, workspace=ws_a
        )
        kb_b = KnowledgeBaseFile.no_workspace_objects.create(
            name="kb-b.pdf", organization=org_b, workspace=ws_b
        )
        req_a = SimpleNamespace(user=user_a, organization=org_a, workspace=ws_a)

        assert workspace_scope.knowledge_base_id_for(org_a, ws_a, kb_a.id) == kb_a.id
        assert workspace_scope.knowledge_base_id_for(org_a, ws_a, kb_b.id) is None
        assert workspace_scope.knowledge_base_id_for(org_a, ws_a, "not-a-uuid") is None
        assert workspace_scope.knowledge_base_queryset_for(None, ws_a).count() == 0

        assert workspace_scope.knowledge_base_in_scope(req_a, kb_a.id) is True
        assert workspace_scope.knowledge_base_in_scope(req_a, kb_b.id) is False
        assert workspace_scope.knowledge_base_in_scope(req_a, "bad-uuid") is False

        sec_a = SecretModel.no_workspace_objects.create(
            name="sec-a", organization=org_a, workspace=ws_a, key="plain-secret-a"
        )
        sec_b = SecretModel.no_workspace_objects.create(
            name="sec-b", organization=org_b, workspace=ws_b, key="plain-secret-b"
        )
        assert (
            workspace_scope.organization_secret_key(sec_a.id, org_a.id)
            == "plain-secret-a"
        )
        with pytest.raises(SecretModel.DoesNotExist):
            workspace_scope.organization_secret_key(sec_b.id, org_a.id)

    def test_scoped_dataset_queryset_enforce_access_and_default_access_only(self):
        org_a, ws_a = org_with_workspace("Scoped DS Access Org")
        member = _create_member("ds-acl-member@example.com", org_a, ws_a)
        ds_open = Dataset.no_workspace_objects.create(
            name="Open DS", organization=org_a, workspace=ws_a
        )
        ds_locked = Dataset.no_workspace_objects.create(
            name="Locked DS", organization=org_a, workspace=ws_a
        )
        DatasetAccessRecord.objects.create(
            dataset=ds_locked, workspace_level="none", grants=[]
        )

        req = SimpleNamespace(user=member, organization=org_a, workspace=ws_a)
        # Default enforce_access=False preserves backward compatibility for existing callers
        assert set(
            workspace_scope.scoped_dataset_queryset(req).values_list("id", flat=True)
        ) == {ds_open.id, ds_locked.id}
        assert set(
            workspace_scope.scoped_dataset_queryset(
                req, enforce_access=False
            ).values_list("id", flat=True)
        ) == {ds_open.id, ds_locked.id}
        # Explicit enforce_access=True applies dataset ACL filtering
        assert set(
            workspace_scope.scoped_dataset_queryset(
                req, enforce_access=True
            ).values_list("id", flat=True)
        ) == {ds_open.id}
        assert set(
            workspace_scope.scoped_dataset_queryset(
                req, default_access_only=True
            ).values_list("id", flat=True)
        ) == {ds_open.id}

        # Synthetic SimpleNamespace user (as passed by internal dashboard scope helpers)
        namespace_req = SimpleNamespace(
            organization=org_a,
            workspace=ws_a,
            user=SimpleNamespace(
                organization=org_a,
                workspace=ws_a,
                is_authenticated=True,
            ),
        )
        assert set(
            workspace_scope.scoped_dataset_queryset(namespace_req).values_list(
                "id", flat=True
            )
        ) == {ds_open.id, ds_locked.id}
        assert set(
            workspace_scope.scoped_dataset_queryset(
                namespace_req, enforce_access=True
            ).values_list("id", flat=True)
        ) == {ds_open.id}

    def test_dashboard_dataset_metrics_materialize_scope_with_namespace_caller(self):
        from tracer.views.dashboard import _materialize_dashboard_query_scope

        org_a, ws_a = org_with_workspace("Dashboard Dataset Scope Org")
        ds_open = Dataset.no_workspace_objects.create(
            name="Dashboard Open DS", organization=org_a, workspace=ws_a
        )
        ds_locked = Dataset.no_workspace_objects.create(
            name="Dashboard Locked DS", organization=org_a, workspace=ws_a
        )
        DatasetAccessRecord.objects.create(
            dataset=ds_locked, workspace_level="none", grants=[]
        )

        # expand_empty_scopes=True materializes all workspace datasets without raising
        expanded = _materialize_dashboard_query_scope(
            {"dataset_ids": []},
            ws_a,
            trace_metrics=[],
            dataset_metrics=[{"source": "datasets"}],
            expand_empty_scopes=True,
        )
        assert expanded["dataset_ids"] == sorted([str(ds_open.id), str(ds_locked.id)])

        # Explicit dataset_ids also succeeds without raising
        explicit = _materialize_dashboard_query_scope(
            {"dataset_ids": [str(ds_open.id)]},
            ws_a,
            trace_metrics=[],
            dataset_metrics=[{"source": "datasets"}],
            expand_empty_scopes=False,
        )
        assert explicit["dataset_ids"] == [str(ds_open.id)]
