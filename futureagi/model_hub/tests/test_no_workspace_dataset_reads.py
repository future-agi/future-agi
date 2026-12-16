"""Regression tests for no-workspace dataset, catalog, and annotation reads.

Covers explicit request-organization and no-workspace authorization across
dataset views, dynamic column helpers, provider/function catalogs, and
annotation views.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.user import OrgApiKey
from model_hub.models import AnnotationTask
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import AnnotationQueue
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import (
    AnnotationTypeChoices,
    DatasetSourceChoices,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import (
    Column,
    Dataset,
    KnowledgeBaseFile,
)
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views import develop_dataset as dd_views
from model_hub.views import dynamic_columns as dc_views
from model_hub.views.annotation_queues import AnnotationQueueViewSet
from model_hub.views.develop_annotations import (
    AnnotationsLabelsViewSet,
    AnnotationTaskViewSet,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.tests.no_workspace_layout import (
    dispatch_get,
    request_for,
)

pytest_plugins = ["tfc.tests.no_workspace_layout"]
pytestmark = pytest.mark.django_db


def _dispatch_post(view, path, *, user, organization, workspace, body=None, **kwargs):
    clear_workspace_context()
    request = APIRequestFactory().post(path, data=body or {}, format="json")
    request.organization = organization
    request.workspace = workspace
    if user is not None:
        force_authenticate(request, user=user)
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        response = view(request, **kwargs)
        if hasattr(response, "render"):
            response.render()
        return response
    finally:
        clear_workspace_context()


def _make_dataset(organization, workspace, name, *, col_name="input"):
    dataset = Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    col = Column.no_workspace_objects.create(
        name=col_name,
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save(update_fields=["column_order"])
    return dataset, col


@pytest.fixture
def dataset_bundle(no_workspace_layout):
    L = no_workspace_layout
    suffix = uuid.uuid4().hex[:6]

    ds_w1, col_w1 = _make_dataset(L.org_a, L.w1, f"DS-W1-{suffix}", col_name="shared")
    ds_w2, col_w2 = _make_dataset(L.org_a, L.w2, f"DS-W2-{suffix}", col_name="shared")
    ds_null, col_null = _make_dataset(
        L.org_a, None, f"DS-NULL-{suffix}", col_name="shared"
    )
    ds_b, col_b = _make_dataset(L.org_b, L.w3, f"DS-B-{suffix}", col_name="shared")

    kb_w1 = KnowledgeBaseFile.no_workspace_objects.create(
        name=f"KB-W1-{suffix}",
        organization=L.org_a,
        workspace=L.w1,
    )
    kb_w2 = KnowledgeBaseFile.no_workspace_objects.create(
        name=f"KB-W2-{suffix}",
        organization=L.org_a,
        workspace=L.w2,
    )
    kb_b = KnowledgeBaseFile.no_workspace_objects.create(
        name=f"KB-B-{suffix}",
        organization=L.org_b,
        workspace=L.w3,
    )

    return SimpleNamespace(
        L=L,
        suffix=suffix,
        ds_w1=ds_w1,
        col_w1=col_w1,
        ds_w2=ds_w2,
        col_w2=col_w2,
        ds_null=ds_null,
        col_null=col_null,
        ds_b=ds_b,
        col_b=col_b,
        kb_w1=kb_w1,
        kb_w2=kb_w2,
        kb_b=kb_b,
    )


class TestHelperExplicitOrgAndNoWorkspace:
    """M1, M10, Must 7 / Gate C2: develop_dataset and dynamic_columns helpers."""

    @pytest.mark.parametrize("mod", [dd_views, dc_views])
    def test_request_organization_does_not_fall_back_to_user_org(
        self, no_workspace_layout, mod
    ):
        L = no_workspace_layout
        req = SimpleNamespace(user=L.admin_a, organization=None, workspace=None)
        assert mod._request_organization(req) is None
        assert list(mod._request_dataset_queryset(req)) == []

    def test_develop_dataset_workspace_filter_ignores_ambient_workspace(
        self, dataset_bundle
    ):
        B = dataset_bundle
        L = B.L
        # Ambient context set to W1, but request explicitly carries workspace=None.
        set_workspace_context(workspace=L.w1, organization=L.org_a, user=L.member_a)
        try:
            req = SimpleNamespace(user=L.member_a, organization=L.org_a, workspace=None)
            assert list(dd_views._request_dataset_queryset(req)) == []
        finally:
            clear_workspace_context()

    @pytest.mark.parametrize("mod", [dd_views, dc_views])
    def test_helper_matrix_for_roles_and_foreign_workspace(self, dataset_bundle, mod):
        B = dataset_bundle
        L = B.L

        # Member with no workspace -> empty.
        assert (
            list(mod._request_dataset_queryset(request_for(L.member_a, L.org_a, None)))
            == []
        )

        # Admin-of-B / Member-of-A with request org A -> empty.
        assert (
            list(
                mod._request_dataset_queryset(
                    request_for(L.admin_b_member_a, L.org_a, None)
                )
            )
            == []
        )

        # Admin / Owner of A with no workspace -> all Org A rows, never Org B.
        for actor in (L.admin_a, L.owner_a):
            ids = set(
                mod._request_dataset_queryset(
                    request_for(actor, L.org_a, None)
                ).values_list("id", flat=True)
            )
            assert ids == {B.ds_w1.id, B.ds_w2.id, B.ds_null.id}

        # Resolved W2 -> W2 only.
        ids_w2 = set(
            mod._request_dataset_queryset(
                request_for(L.w2_member, L.org_a, L.w2)
            ).values_list("id", flat=True)
        )
        assert ids_w2 == {B.ds_w2.id}

        # Foreign default workspace (W3 of org B) with request org A -> empty.
        assert (
            list(mod._request_dataset_queryset(request_for(L.admin_a, L.org_a, L.w3)))
            == []
        )

        # Missing workspace attribute -> empty.
        missing_ws = SimpleNamespace(user=L.admin_a, organization=L.org_a)
        assert list(mod._request_dataset_queryset(missing_ws)) == []


class TestDatasetViewsNoWorkspaceScope:
    """M2, M3, M4+Must 8, M5, M6, M7, M11, M12."""

    def test_get_datasets_view_matrix(self, dataset_bundle):
        B = dataset_bundle
        L = B.L
        view = dd_views.GetDatasetsView.as_view()
        path = "/model-hub/develops/get-datasets/"

        def _names(user, org, ws):
            resp = dispatch_get(view, path, user=user, organization=org, workspace=ws)
            assert resp.status_code == status.HTTP_200_OK
            rows = resp.data.get("result", {}).get("datasets", [])
            return {row["name"] for row in rows}

        assert _names(L.member_a, L.org_a, None) == set()
        assert _names(L.admin_b_member_a, L.org_a, None) == set()
        assert _names(L.admin_a, None, None) == set()
        assert _names(L.admin_a, L.org_a, L.w3) == set()

        expected_a = {B.ds_w1.name, B.ds_w2.name, B.ds_null.name}
        assert _names(L.admin_a, L.org_a, None) == expected_a
        assert _names(L.owner_a, L.org_a, None) == expected_a
        assert _names(L.w2_member, L.org_a, L.w2) == {B.ds_w2.name}

    def test_get_datasets_view_real_user_key_auth(self, dataset_bundle):
        """End-to-end user-key request without workspace memberships."""
        B = dataset_bundle
        L = B.L

        member_key = OrgApiKey.objects.create(
            name=f"member-key-{B.suffix}",
            organization=L.org_a,
            workspace=None,
            user=L.member_a,
            type="user",
        )
        admin_key = OrgApiKey.objects.create(
            name=f"admin-key-{B.suffix}",
            organization=L.org_a,
            workspace=None,
            user=L.admin_a,
            type="user",
        )

        member_client = APIClient()
        member_client.credentials(
            HTTP_X_API_KEY=member_key.api_key,
            HTTP_X_SECRET_KEY=member_key.secret_key,
        )
        member_resp = member_client.get("/model-hub/develops/get-datasets/")
        assert member_resp.status_code == status.HTTP_403_FORBIDDEN, member_resp.data
        assert member_resp.data.get("code") == "no_workspace_access"

        admin_client = APIClient()
        admin_client.credentials(
            HTTP_X_API_KEY=admin_key.api_key,
            HTTP_X_SECRET_KEY=admin_key.secret_key,
        )
        admin_resp = admin_client.get("/model-hub/develops/get-datasets/")
        assert admin_resp.status_code == status.HTTP_200_OK, admin_resp.data
        admin_names = {
            row["name"] for row in admin_resp.data.get("result", {}).get("datasets", [])
        }
        # With an org default workspace (W1), real user-key auth resolves W1 (W1 + legacy NULL).
        assert admin_names == {B.ds_w1.name, B.ds_null.name}

    def test_get_dataset_table_view_scope(self, dataset_bundle):
        B = dataset_bundle
        L = B.L
        view = dd_views.GetDatasetTableView.as_view()
        path = f"/model-hub/develops/get-dataset-table/{B.ds_w1.id}/"

        # Member without workspace -> 404.
        r_mem = dispatch_get(
            view,
            path,
            user=L.member_a,
            organization=L.org_a,
            workspace=None,
            dataset_id=B.ds_w1.id,
        )
        assert r_mem.status_code == status.HTTP_404_NOT_FOUND

        # Admin without workspace -> 200 for Org A, 404 for Org B.
        r_adm = dispatch_get(
            view,
            path,
            user=L.admin_a,
            organization=L.org_a,
            workspace=None,
            dataset_id=B.ds_w1.id,
        )
        assert r_adm.status_code == status.HTTP_200_OK

        r_adm_b = dispatch_get(
            view,
            f"/model-hub/develops/get-dataset-table/{B.ds_b.id}/",
            user=L.admin_a,
            organization=L.org_a,
            workspace=None,
            dataset_id=B.ds_b.id,
        )
        assert r_adm_b.status_code == status.HTTP_404_NOT_FOUND

        # Resolved W2 cannot read W1 dataset.
        r_w2 = dispatch_get(
            view,
            path,
            user=L.w2_member,
            organization=L.org_a,
            workspace=L.w2,
            dataset_id=B.ds_w1.id,
        )
        assert r_w2.status_code == status.HTTP_404_NOT_FOUND

    def test_get_column_detail_view_intersects_dataset_and_scope(self, dataset_bundle):
        """M4 + Must 8: foreign column ID in column_order is never returned."""
        B = dataset_bundle
        L = B.L
        # Inject foreign org B column UUID into ds_w1.column_order.
        B.ds_w1.column_order = [str(B.col_w1.id), str(B.col_b.id), str(B.col_w2.id)]
        B.ds_w1.save(update_fields=["column_order"])

        view = dd_views.GetColumnDetailView.as_view()
        path = f"/model-hub/develops/get-column-detail/{B.ds_w1.id}/"

        # Member without workspace -> denied (400 Dataset Not Found).
        r_mem = dispatch_get(
            view,
            path,
            user=L.member_a,
            organization=L.org_a,
            workspace=None,
            dataset_id=B.ds_w1.id,
        )
        assert r_mem.status_code == status.HTTP_400_BAD_REQUEST

        # Admin without workspace -> 200 with ONLY ds_w1's own column.
        r_adm = dispatch_get(
            view,
            path,
            user=L.admin_a,
            organization=L.org_a,
            workspace=None,
            dataset_id=B.ds_w1.id,
        )
        assert r_adm.status_code == status.HTTP_200_OK
        col_ids = {row["id"] for row in r_adm.data.get("result", {}).get("columns", [])}
        assert col_ids == {str(B.col_w1.id)}

    def test_get_datasets_names_view_scope(self, dataset_bundle):
        B = dataset_bundle
        L = B.L
        view = dd_views.GetDatasetsNamesView.as_view()
        path = "/model-hub/develops/get-datasets-names/"

        for query in ({}, {"base_column_name": "shared"}):
            r_mem = dispatch_get(
                view,
                path,
                user=L.member_a,
                organization=L.org_a,
                workspace=None,
                query=query,
            )
            assert r_mem.status_code == status.HTTP_200_OK
            assert r_mem.data["result"]["datasets"] == []

            r_adm = dispatch_get(
                view,
                path,
                user=L.admin_a,
                organization=L.org_a,
                workspace=None,
                query=query,
            )
            assert r_adm.status_code == status.HTTP_200_OK
            got = {d["name"] for d in r_adm.data["result"]["datasets"]}
            assert got == {B.ds_w1.name, B.ds_w2.name, B.ds_null.name}

    def test_download_dataset_view_scope(self, dataset_bundle):
        B = dataset_bundle
        L = B.L
        view = dd_views.DownloadDatasetView.as_view()
        path = f"/model-hub/develops/download-dataset/{B.ds_w1.id}/"

        assert (
            dispatch_get(
                view,
                path,
                user=L.member_a,
                organization=L.org_a,
                workspace=None,
                dataset_id=B.ds_w1.id,
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            dispatch_get(
                view,
                path,
                user=L.admin_a,
                organization=L.org_a,
                workspace=None,
                dataset_id=B.ds_w1.id,
            ).status_code
            == status.HTTP_200_OK
        )
        assert (
            dispatch_get(
                view,
                path,
                user=L.w2_member,
                organization=L.org_a,
                workspace=L.w2,
                dataset_id=B.ds_w1.id,
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )

    def test_get_base_columns_view_scope(self, dataset_bundle):
        B = dataset_bundle
        L = B.L
        view = dd_views.GetBaseColumnsView.as_view()
        path = "/model-hub/develops/get-base-columns/"

        assert (
            dispatch_get(
                view,
                path,
                user=L.member_a,
                organization=L.org_a,
                workspace=None,
                query={"dataset_ids": [str(B.ds_w1.id)]},
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        r_adm = dispatch_get(
            view,
            path,
            user=L.admin_a,
            organization=L.org_a,
            workspace=None,
            query={"dataset_ids": [str(B.ds_w1.id), str(B.ds_w2.id)]},
        )
        assert r_adm.status_code == status.HTTP_200_OK
        assert r_adm.data["result"]["base_columns"] == ["shared"]

        # Org B dataset rejected even for Admin of A.
        assert (
            dispatch_get(
                view,
                path,
                user=L.admin_a,
                organization=L.org_a,
                workspace=None,
                query={"dataset_ids": [str(B.ds_b.id)]},
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

    def test_column_config_view_and_json_schema_view_scope(self, dataset_bundle):
        B = dataset_bundle
        L = B.L
        col_view = dd_views.ColumnConfigView.as_view()
        json_view = dd_views.GetJsonColumnSchemaView.as_view()

        # M11 ColumnConfigView: member/no-workspace -> 404; foreign default ws -> 404;
        # admin/no-workspace -> resolves column (400 Invalid source for OTHERS, not 404).
        assert (
            dispatch_get(
                col_view,
                f"/model-hub/develops/column-config/{B.col_w1.id}/",
                user=L.member_a,
                organization=L.org_a,
                workspace=None,
                column_id=B.col_w1.id,
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            dispatch_get(
                col_view,
                f"/model-hub/develops/column-config/{B.col_w1.id}/",
                user=L.admin_a,
                organization=L.org_a,
                workspace=L.w3,
                column_id=B.col_w1.id,
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            dispatch_get(
                col_view,
                f"/model-hub/develops/column-config/{B.col_w1.id}/",
                user=L.admin_a,
                organization=L.org_a,
                workspace=None,
                column_id=B.col_w1.id,
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

        # M12 GetJsonColumnSchemaView
        assert (
            dispatch_get(
                json_view,
                f"/model-hub/develops/json-column-schema/{B.ds_w1.id}/",
                user=L.member_a,
                organization=L.org_a,
                workspace=None,
                dataset_id=B.ds_w1.id,
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            dispatch_get(
                json_view,
                f"/model-hub/develops/json-column-schema/{B.ds_w1.id}/",
                user=L.admin_a,
                organization=L.org_a,
                workspace=None,
                dataset_id=B.ds_w1.id,
            ).status_code
            == status.HTTP_200_OK
        )


class TestKnowledgeBaseAndCatalogViews:
    """M8, M9, M13, Must 6a (GetFunctionList), Must 6b (GetProviderStatusView)."""

    def test_knowledge_base_views_scope(self, dataset_bundle):
        B = dataset_bundle
        L = B.L

        list_view = dd_views.ListKnowledgeBaseDetailsView.as_view()
        details_view = dd_views.GetKnowledgeBaseDetailsView.as_view()
        existing_view = dd_views.ExistingKnowledgeBaseView.as_view()

        # ListKnowledgeBaseDetailsView
        r_mem = dispatch_get(
            list_view,
            "/model-hub/develops/list-kb/",
            user=L.member_a,
            organization=L.org_a,
            workspace=None,
        )
        assert r_mem.status_code == status.HTTP_200_OK
        assert r_mem.data["result"]["table_data"] == []

        r_adm = dispatch_get(
            list_view,
            "/model-hub/develops/list-kb/",
            user=L.admin_a,
            organization=L.org_a,
            workspace=None,
        )
        assert r_adm.status_code == status.HTTP_200_OK
        assert {r["name"] for r in r_adm.data["result"]["table_data"]} == {
            B.kb_w1.name,
            B.kb_w2.name,
        }

        # GetKnowledgeBaseDetailsView
        r_det_mem = dispatch_get(
            details_view,
            "/model-hub/develops/get-kb/",
            user=L.member_a,
            organization=L.org_a,
            workspace=None,
        )
        assert r_det_mem.status_code == status.HTTP_200_OK
        assert r_det_mem.data["result"] == {}

        # ExistingKnowledgeBaseView
        r_ex_mem = _dispatch_post(
            existing_view,
            "/model-hub/develops/existing-kb/",
            user=L.member_a,
            organization=L.org_a,
            workspace=None,
            body={"kb_id": str(B.kb_w1.id)},
        )
        assert r_ex_mem.status_code == status.HTTP_400_BAD_REQUEST

        r_ex_adm = _dispatch_post(
            existing_view,
            "/model-hub/develops/existing-kb/",
            user=L.admin_a,
            organization=L.org_a,
            workspace=None,
            body={"kb_id": str(B.kb_w1.id)},
        )
        assert r_ex_adm.status_code == status.HTTP_200_OK

    def test_get_function_list_excludes_tenant_templates_with_catalog_name(
        self, no_workspace_layout
    ):
        """Must 6a: tenant template sharing a FUNCTION_CONFIG_EVALS name never leaks."""
        L = no_workspace_layout
        catalog_name = dd_views.FUNCTION_CONFIG_EVALS[0]
        tenant_tpl = EvalTemplate.no_workspace_objects.create(
            name=catalog_name,
            owner=OwnerChoices.USER.value,
            organization=L.org_b,
            workspace=L.w3,
            config={"output": "Pass/Fail"},
            criteria="tenant secret",
            eval_type="code",
        )
        sys_tpl = EvalTemplate.no_workspace_objects.create(
            name=catalog_name,
            owner=OwnerChoices.SYSTEM.value,
            organization=None,
            workspace=None,
            config={"output": "Pass/Fail"},
            criteria="system func",
            eval_type="code",
        )

        resp = dispatch_get(
            dd_views.GetFunctionList.as_view(),
            "/model-hub/develops/get-function-list/",
            user=L.member_a,
            organization=L.org_a,
            workspace=None,
        )
        assert resp.status_code == status.HTTP_200_OK
        ids = {str(item["id"]) for item in resp.data["result"]["functions"]}
        assert str(sys_tpl.id) in ids
        assert str(tenant_tpl.id) not in ids

    def test_get_provider_status_view_hides_keys_for_no_workspace_member(
        self, no_workspace_layout
    ):
        """Must 6b: catalog stays 200, tenant ApiKey rows withheld for no-workspace member."""
        L = no_workspace_layout
        ApiKey.no_workspace_objects.create(
            organization=L.org_a,
            workspace=L.w1,
            provider="openai",
            key="sk-synthetic-test-key-a",
            user=L.admin_a,
        )
        view = dd_views.GetProviderStatusView.as_view()
        path = "/model-hub/develops/get-provider-status/"

        r_mem = dispatch_get(
            view, path, user=L.member_a, organization=L.org_a, workspace=None
        )
        assert r_mem.status_code == status.HTTP_200_OK
        assert all(not p["has_key"] for p in r_mem.data["result"]["providers"])

        r_adm = dispatch_get(
            view, path, user=L.admin_a, organization=L.org_a, workspace=None
        )
        assert r_adm.status_code == status.HTTP_200_OK
        openai_entry = next(
            p for p in r_adm.data["result"]["providers"] if p["provider"] == "openai"
        )
        assert openai_entry["has_key"] is True

    def test_get_eval_config_view_scope(self, no_workspace_layout):
        """M13: system template readable (api_key_available=False for member); tenant scoped."""
        L = no_workspace_layout
        ApiKey.no_workspace_objects.create(
            organization=L.org_a,
            workspace=L.w1,
            provider="openai",
            key="sk-synthetic-test-key-a2",
            user=L.admin_a,
        )
        sys_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"sys-eval-{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.SYSTEM.value,
            organization=None,
            workspace=None,
            config={"output": "Pass/Fail", "required_keys": ["output"]},
            criteria="system",
            eval_type="code",
        )
        user_tpl_w1 = EvalTemplate.no_workspace_objects.create(
            name=f"user-eval-w1-{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=L.org_a,
            workspace=L.w1,
            config={"output": "Pass/Fail", "required_keys": ["output"]},
            criteria="user w1",
            eval_type="code",
        )
        view = dd_views.GetEvalConfigView.as_view()
        path = "/model-hub/develops/get-eval-config/"

        # System template readable by member/no-workspace, but api_key_available is False.
        r_sys = dispatch_get(
            view,
            path,
            user=L.member_a,
            organization=L.org_a,
            workspace=None,
            query={"eval_id": str(sys_tpl.id)},
        )
        assert r_sys.status_code == status.HTTP_200_OK
        assert r_sys.data["result"]["eval"]["api_key_available"] is False

        # Tenant template denied to member/no-workspace and W2 member, allowed to admin/no-workspace.
        assert (
            dispatch_get(
                view,
                path,
                user=L.member_a,
                organization=L.org_a,
                workspace=None,
                query={"eval_id": str(user_tpl_w1.id)},
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert (
            dispatch_get(
                view,
                path,
                user=L.w2_member,
                organization=L.org_a,
                workspace=L.w2,
                query={"eval_id": str(user_tpl_w1.id)},
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert (
            dispatch_get(
                view,
                path,
                user=L.admin_a,
                organization=L.org_a,
                workspace=None,
                query={"eval_id": str(user_tpl_w1.id)},
            ).status_code
            == status.HTTP_200_OK
        )


class TestAnnotationViewsNoWorkspaceScope:
    """A1 (AnnotationTaskViewSet), A2 (AnnotationsLabelsViewSet), A3 (AnnotationQueueViewSet)."""

    def test_annotation_task_viewset_scope(self, no_workspace_layout):
        L = no_workspace_layout
        suffix = uuid.uuid4().hex[:6]
        model_a = AIModel.objects.create(
            user_model_id=f"model-a-{suffix}",
            organization=L.org_a,
            workspace=L.w1,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        )
        model_b = AIModel.objects.create(
            user_model_id=f"model-b-{suffix}",
            organization=L.org_b,
            workspace=L.w3,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        )
        t_w1 = AnnotationTask.objects.create(
            task_name=f"Task-W1-{suffix}",
            ai_model=model_a,
            organization=L.org_a,
            workspace=L.w1,
        )
        t_w2 = AnnotationTask.objects.create(
            task_name=f"Task-W2-{suffix}",
            ai_model=model_a,
            organization=L.org_a,
            workspace=L.w2,
        )
        AnnotationTask.objects.create(
            task_name=f"Task-B-{suffix}",
            ai_model=model_b,
            organization=L.org_b,
            workspace=L.w3,
        )

        def _task_ids(user, org, ws):
            req = APIRequestFactory().get("/model-hub/annotation-tasks/")
            req.user = user
            req.organization = org
            req.workspace = ws
            vs = AnnotationTaskViewSet()
            vs.request = req
            vs.request.query_params = req.GET
            return set(vs.get_queryset().values_list("id", flat=True))

        assert _task_ids(L.member_a, L.org_a, None) == set()
        assert _task_ids(L.admin_b_member_a, L.org_a, None) == set()
        assert _task_ids(L.admin_a, None, None) == set()
        assert _task_ids(L.admin_a, L.org_a, L.w3) == set()
        assert _task_ids(L.admin_a, L.org_a, None) == {t_w1.id, t_w2.id}
        assert _task_ids(L.w2_member, L.org_a, L.w2) == {t_w2.id}

    def test_annotations_labels_and_queue_archived_scope(self, no_workspace_layout):
        L = no_workspace_layout
        suffix = uuid.uuid4().hex[:6]
        lbl_a = AnnotationsLabels.no_workspace_objects.create(
            name=f"Lbl-A-{suffix}",
            type=AnnotationTypeChoices.TEXT.value,
            organization=L.org_a,
            workspace=L.w1,
            deleted=True,
        )
        AnnotationsLabels.no_workspace_objects.create(
            name=f"Lbl-B-{suffix}",
            type=AnnotationTypeChoices.TEXT.value,
            organization=L.org_b,
            workspace=L.w3,
            deleted=True,
        )
        q_a = AnnotationQueue.no_workspace_objects.create(
            name=f"Queue-A-{suffix}",
            organization=L.org_a,
            workspace=L.w1,
            deleted=True,
        )
        AnnotationQueue.no_workspace_objects.create(
            name=f"Queue-B-{suffix}",
            organization=L.org_b,
            workspace=L.w3,
            deleted=True,
        )

        def _scoped_labels(user, org, ws):
            vs = AnnotationsLabelsViewSet()
            vs.request = request_for(user, org, ws)
            return set(
                vs._scope_all_objects_to_request(
                    AnnotationsLabels.all_objects.filter(deleted=True)
                ).values_list("id", flat=True)
            )

        def _scoped_queues(user, org, ws):
            vs = AnnotationQueueViewSet()
            vs.request = request_for(user, org, ws)
            return set(
                vs._scope_all_objects_to_request(
                    AnnotationQueue.all_objects.filter(deleted=True)
                ).values_list("id", flat=True)
            )

        assert _scoped_labels(L.member_a, L.org_a, None) == set()
        assert _scoped_labels(L.admin_b_member_a, L.org_a, None) == set()
        assert _scoped_labels(L.admin_a, None, None) == set()
        assert _scoped_labels(L.admin_a, L.org_a, None) == {lbl_a.id}

        assert _scoped_queues(L.member_a, L.org_a, None) == set()
        assert _scoped_queues(L.admin_b_member_a, L.org_a, None) == set()
        assert _scoped_queues(L.admin_a, None, None) == set()
        assert _scoped_queues(L.admin_a, L.org_a, None) == {q_a.id}
