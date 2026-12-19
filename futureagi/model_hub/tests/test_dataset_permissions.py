"""Tests for dataset_permissions ACL enforcement and secure_dataset_routes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from django.urls import include, path
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.views import APIView

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.tests.legacy_org_helpers import org_with_workspace
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.dataset_share import DatasetAccessRecord
from model_hub.models.develop_dataset import Column, Dataset, Row
from model_hub.models.experiments import ExperimentsTable
from model_hub.services import dataset_permissions as perms
from model_hub.services import dataset_share as sharing
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context


def _make_member(email: str, org, ws, *, level=Level.MEMBER):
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
class TestDatasetPermissionsAndRoutes:
    def test_visible_datasets_and_default_access_datasets(self):
        org, ws = org_with_workspace("Dataset Perms Org")
        admin = _make_member("dp-admin@example.com", org, ws, level=Level.ADMIN)
        member = _make_member("dp-member@example.com", org, ws, level=Level.MEMBER)
        other = _make_member("dp-other@example.com", org, ws, level=Level.MEMBER)

        ds_default = Dataset.no_workspace_objects.create(
            name="Default DS", organization=org, workspace=ws
        )
        ds_hidden = Dataset.no_workspace_objects.create(
            name="Hidden DS", organization=org, workspace=ws, user=other
        )
        ds_denied_user = Dataset.no_workspace_objects.create(
            name="Denied User DS", organization=org, workspace=ws, user=other
        )
        ds_granted_user = Dataset.no_workspace_objects.create(
            name="Granted User DS", organization=org, workspace=ws, user=other
        )

        DatasetAccessRecord.objects.create(
            dataset=ds_hidden, workspace_level="none", grants=[]
        )
        DatasetAccessRecord.objects.create(
            dataset=ds_denied_user,
            workspace_level="edit_run",
            grants=[{"user_id": str(member.pk), "level": "none"}],
        )
        DatasetAccessRecord.objects.create(
            dataset=ds_granted_user,
            workspace_level="none",
            grants=[{"user_id": str(member.pk), "level": "view"}],
        )

        all_ds = Dataset.no_workspace_objects.filter(organization=org, deleted=False)
        admin_req = SimpleNamespace(user=admin, organization=org, workspace=ws)
        member_req = SimpleNamespace(user=member, organization=org, workspace=ws)
        anon_req = SimpleNamespace(user=None, organization=org, workspace=ws)

        # Admin sees all datasets
        assert set(
            perms.visible_datasets(admin_req, all_ds).values_list("id", flat=True)
        ) == {
            ds_default.id,
            ds_hidden.id,
            ds_denied_user.id,
            ds_granted_user.id,
        }
        # Member sees default + explicitly granted, excludes workspace_level=none and user none
        assert set(
            perms.visible_datasets(member_req, all_ds).values_list("id", flat=True)
        ) == {ds_default.id, ds_granted_user.id}
        # Unauthenticated sees none
        assert perms.visible_datasets(anon_req, all_ds).count() == 0
        # default_access_datasets keeps only ds_default
        assert set(
            perms.default_access_datasets(all_ds).values_list("id", flat=True)
        ) == {ds_default.id}
        # visible_related explicitly enforces dataset ACLs even with default enforce_access=False
        assert set(
            perms.visible_related(member_req, all_ds).values_list("id", flat=True)
        ) == {ds_default.id, ds_granted_user.id}

    def test_visible_datasets_handles_non_user_principal_safely(self):
        org, ws = org_with_workspace("Non-User Principal Org")
        owner = _make_member("nonuser-owner@example.com", org, ws, level=Level.ADMIN)

        ds_default = Dataset.no_workspace_objects.create(
            name="Non-User Default DS", organization=org, workspace=ws, user=owner
        )
        ds_locked = Dataset.no_workspace_objects.create(
            name="Non-User Locked DS", organization=org, workspace=ws, user=owner
        )
        DatasetAccessRecord.objects.create(
            dataset=ds_locked, workspace_level="none", grants=[]
        )

        all_ds = Dataset.no_workspace_objects.filter(organization=org, deleted=False)

        # SimpleNamespace authenticated user without pk (e.g. dashboard scope helper)
        ns_req = SimpleNamespace(
            organization=org,
            workspace=ws,
            user=SimpleNamespace(
                organization=org,
                workspace=ws,
                is_authenticated=True,
            ),
        )
        assert set(
            perms.visible_datasets(ns_req, all_ds).values_list("id", flat=True)
        ) == {ds_default.id}

        # Non-User principal even with a fake pk fails closed without ORM lookup error
        ns_pk_req = SimpleNamespace(
            organization=org,
            workspace=ws,
            user=SimpleNamespace(is_authenticated=True, pk="not-a-real-user"),
        )
        assert set(
            perms.visible_datasets(ns_pk_req, all_ds).values_list("id", flat=True)
        ) == {ds_default.id}

        # Unsaved User instance (pk=None) fails closed safely
        unsaved_user = User(email="unsaved@example.com", organization=org)
        unsaved_req = SimpleNamespace(organization=org, workspace=ws, user=unsaved_user)
        assert set(
            perms.visible_datasets(unsaved_req, all_ds).values_list("id", flat=True)
        ) == {ds_default.id}

        # Principal missing is_authenticated attribute fails closed to empty queryset
        missing_auth_req = SimpleNamespace(
            organization=org, workspace=ws, user=SimpleNamespace()
        )
        assert perms.visible_datasets(missing_auth_req, all_ds).count() == 0

    def test_reference_scan_and_depth_limit(self):
        org, ws = org_with_workspace("Ref Scan Org")
        ds = Dataset.no_workspace_objects.create(
            name="Ref DS", organization=org, workspace=ws
        )
        row = Row.no_workspace_objects.create(dataset=ds, order=1)

        found: dict = {}
        perms._references(
            {
                "payload": f'{{"dataset_id": "{ds.id}"}}',
                "source_type": "dataset_row",
                "source_id": str(row.id),
            },
            found,
        )
        assert ds.id in found["dataset"]
        assert row.id in found["row"]

        # Exceeding MAX_REFERENCE_SCAN_DEPTH raises 400 SharingRefusal
        nested: dict = {}
        cursor = nested
        for _ in range(perms.MAX_REFERENCE_SCAN_DEPTH + 5):
            nxt: dict = {}
            cursor["a"] = nxt
            cursor = nxt
        with pytest.raises(sharing.SharingRefusal) as exc_info:
            perms._references(nested, {})
        assert exc_info.value.status_code == 400

    def test_operation_permission_mapping_and_expression_fail_closed(self):
        class GetRowDataView:
            pass

        class DownloadDatasetView:
            pass

        class DeleteDatasetView:
            pass

        class ExperimentRerunV2View:
            pass

        class ExpressionColumnView:
            pass

        class CustomEditView:
            pass

        assert (
            perms.operation_permission(SimpleNamespace(method="POST"), GetRowDataView())
            == "view"
        )
        assert (
            perms.operation_permission(
                SimpleNamespace(method="GET"), DownloadDatasetView()
            )
            == "download"
        )
        assert (
            perms.operation_permission(
                SimpleNamespace(method="DELETE"), DeleteDatasetView()
            )
            == "manage"
        )
        assert (
            perms.operation_permission(
                SimpleNamespace(method="POST"), ExperimentRerunV2View()
            )
            == "run"
        )
        # ExpressionColumnView fails closed to "edit" when optional view module is absent
        assert (
            perms.operation_permission(
                SimpleNamespace(method="POST", data={"dry_run": True}),
                ExpressionColumnView(),
            )
            == "edit"
        )
        assert (
            perms.operation_permission(SimpleNamespace(method="POST"), CustomEditView())
            == "edit"
        )
        assert (
            perms.operation_permission(SimpleNamespace(method="GET"), CustomEditView())
            == "view"
        )

    def test_enforce_dataset_operation_indirect_row_and_snapshot_inheritance(self):
        org, ws = org_with_workspace("Enforce ACL Org")
        member = _make_member("enforce-member@example.com", org, ws, level=Level.MEMBER)
        owner = _make_member("enforce-owner@example.com", org, ws, level=Level.ADMIN)

        source_ds = Dataset.no_workspace_objects.create(
            name="Source DS", organization=org, workspace=ws, user=owner
        )
        snap_ds = Dataset.no_workspace_objects.create(
            name="Snapshot DS", organization=org, workspace=ws, user=owner
        )
        ExperimentsTable.no_workspace_objects.create(
            name="Exp Snap",
            dataset=source_ds,
            snapshot_dataset=snap_ds,
        )
        row = Row.no_workspace_objects.create(dataset=source_ds, order=1)
        col = Column.no_workspace_objects.create(
            name="c1",
            dataset=source_ds,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        # Grant member view-only on source_ds; snap_ds inherits source_ds ACL!
        DatasetAccessRecord.objects.create(
            dataset=source_ds,
            workspace_level="view",
            grants=[],
        )

        class EditRowView:
            pass

        class ReadRowView:
            dataset_acl_checked: dict | None = None

        req_post = SimpleNamespace(
            user=member,
            organization=org,
            workspace=ws,
            method="POST",
            query_params={},
            data={"row_id": str(row.id)},
        )
        # View-only user trying to edit via indirect row_id is refused with 403
        with pytest.raises(sharing.SharingRefusal) as exc_info:
            perms.enforce_dataset_operation(req_post, EditRowView(), {})
        assert exc_info.value.status_code == 403

        # View-only user trying to edit snapshot_dataset inherits source_ds view-only ACL -> 403
        req_snap_edit = SimpleNamespace(
            user=member,
            organization=org,
            workspace=ws,
            method="POST",
            query_params={},
            data={"dataset_id": str(snap_ds.id)},
        )
        with pytest.raises(sharing.SharingRefusal) as exc_info:
            perms.enforce_dataset_operation(req_snap_edit, EditRowView(), {})
        assert exc_info.value.status_code == 403

        # Read operation via indirect column_id succeeds and records dataset_acl_checked
        read_view = ReadRowView()
        req_get = SimpleNamespace(
            user=member,
            organization=org,
            workspace=ws,
            method="GET",
            query_params={},
            data={},
        )
        perms.enforce_dataset_operation(
            read_view_req := req_get, read_view, {"column_id": str(col.id)}
        )
        assert read_view_req is req_get
        assert read_view.dataset_acl_checked is not None
        assert source_ds.pk in read_view.dataset_acl_checked

    def test_secure_dataset_routes_blocks_handler_before_execution_and_scopes_queryset(
        self,
    ):
        org, ws = org_with_workspace("Secure Routes Org")
        owner = _make_member("route-owner@example.com", org, ws, level=Level.ADMIN)
        member = _make_member("route-member@example.com", org, ws, level=Level.MEMBER)

        ds_denied = Dataset.no_workspace_objects.create(
            name="Denied Route DS", organization=org, workspace=ws, user=owner
        )
        ds_allowed = Dataset.no_workspace_objects.create(
            name="Allowed Route DS", organization=org, workspace=ws, user=owner
        )
        DatasetAccessRecord.objects.create(
            dataset=ds_denied, workspace_level="none", grants=[]
        )
        DatasetAccessRecord.objects.create(
            dataset=ds_allowed, workspace_level="view", grants=[]
        )

        handler_called = []

        class SampleDatasetEndpoint(APIView):
            permission_classes = []

            def get_queryset(self):
                return Dataset.no_workspace_objects.filter(
                    organization=org, deleted=False
                )

            def get(self, request, dataset_id=None):
                handler_called.append(("get", str(dataset_id)))
                ids = list(self.get_queryset().values_list("id", flat=True))
                return Response({"status": True, "ids": [str(i) for i in ids]})

            def post(self, request, dataset_id=None):
                handler_called.append(("post", str(dataset_id)))
                return Response({"status": True})

        inner_patterns = [
            path("datasets/<uuid:dataset_id>/", SampleDatasetEndpoint.as_view()),
            path("datasets/", SampleDatasetEndpoint.as_view()),
        ]
        wrapped_patterns = [path("v2/", include(inner_patterns))]
        perms.secure_dataset_routes(wrapped_patterns)

        factory = APIRequestFactory()

        # 1. GET on denied dataset -> 403, handler NEVER called
        req_denied: Any = factory.get(f"/v2/datasets/{ds_denied.id}/")
        force_authenticate(req_denied, user=member)
        req_denied.organization = org
        req_denied.workspace = ws
        view_fn = inner_patterns[0].callback
        resp_denied = view_fn(req_denied, dataset_id=str(ds_denied.id))
        assert resp_denied.status_code == 403
        assert resp_denied.data["code"] == "permission_denied"
        assert handler_called == []

        # 2. POST (edit) on view-only dataset -> 403, handler NEVER called
        req_edit_view_only: Any = factory.post(
            f"/v2/datasets/{ds_allowed.id}/", {}, format="json"
        )
        force_authenticate(req_edit_view_only, user=member)
        req_edit_view_only.organization = org
        req_edit_view_only.workspace = ws
        resp_edit = view_fn(req_edit_view_only, dataset_id=str(ds_allowed.id))
        assert resp_edit.status_code == 403
        assert handler_called == []

        # 3. GET list -> handler executes and wrapped get_queryset excludes ds_denied
        req_list: Any = factory.get("/v2/datasets/")
        force_authenticate(req_list, user=member)
        req_list.organization = org
        req_list.workspace = ws
        resp_list = inner_patterns[1].callback(req_list)
        assert resp_list.status_code == 200
        assert resp_list.data["ids"] == [str(ds_allowed.id)]
        assert len(handler_called) == 1
