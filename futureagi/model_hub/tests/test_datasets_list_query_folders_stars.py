"""Integration and security tests for Datasets List V2 query, folders, and stars."""

from __future__ import annotations

import json
import uuid

import pytest
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agent_playground.models.graph import Graph
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
)
from model_hub.models.dataset_folders import DatasetFolder
from model_hub.models.dataset_stars import DatasetStar
from model_hub.models.develop_dataset import Column, Dataset, Row
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.serializers.dataset_folders import (
    FolderListResponseSerializer,
    FolderMoveResponseSerializer,
    FolderResponseSerializer,
)
from model_hub.serializers.dataset_query import DatasetQueryResponseSerializer
from model_hub.serializers.develop_dataset_contracts import (
    DatasetStarResponseSerializer,
    DevelopDatasetMessageResponseSerializer,
)
from model_hub.services.dataset_folders import filter_dataset_folders
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _create_user_with_membership(
    organization,
    workspace,
    *,
    org_role=OrganizationRoles.ADMIN,
    org_level=Level.ADMIN,
    ws_role=OrganizationRoles.WORKSPACE_ADMIN,
    ws_level=Level.WORKSPACE_ADMIN,
    prefix="ds-v2-user",
):
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=prefix,
        organization=organization,
        organization_role=org_role,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": ws_role,
                "level": ws_level,
                "organization_membership": org_membership,
                "is_active": True,
            },
        )
    return user


def _jwt_client(user, organization, workspace=None):
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    headers = {
        "HTTP_AUTHORIZATION": f"Bearer {login.data['access']}",
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
    }
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


def _make_dataset(
    org,
    ws,
    user,
    name,
    *,
    source=DatasetSourceChoices.BUILD.value,
    folder=None,
    description="",
    tags=None,
    metadata=None,
    agent_ids=None,
    deleted=False,
):
    config = {"agent_ids": [str(a) for a in agent_ids]} if agent_ids else {}
    return Dataset.no_workspace_objects.create(
        name=name,
        description=description,
        tags=list(tags or []),
        metadata=dict(metadata or {}),
        folder=folder,
        dataset_config=config,
        organization=org,
        workspace=ws,
        user=user,
        source=source,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        column_order=[],
        column_config={},
        deleted=deleted,
    )


def _setup_multi_tenant_env():
    org_a = Organization.objects.create(name="Org A")
    ws_a1 = Workspace.objects.create(name="WS A1", organization=org_a, is_default=True)
    ws_a2 = Workspace.objects.create(name="WS A2", organization=org_a, is_default=False)
    admin_a1 = _create_user_with_membership(
        org_a,
        ws_a1,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="admin-a1",
    )
    admin_a2 = _create_user_with_membership(
        org_a,
        ws_a2,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="admin-a2",
    )
    viewer_a1 = _create_user_with_membership(
        org_a,
        ws_a1,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="viewer-a1",
    )
    member_no_ws = _create_user_with_membership(
        org_a,
        None,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        prefix="member-nows",
    )

    org_b = Organization.objects.create(name="Org B")
    ws_b = Workspace.objects.create(name="WS B", organization=org_b, is_default=True)
    admin_b = _create_user_with_membership(org_b, ws_b, prefix="admin-b")

    return {
        "org_a": org_a,
        "ws_a1": ws_a1,
        "ws_a2": ws_a2,
        "admin_a1": admin_a1,
        "admin_a2": admin_a2,
        "viewer_a1": viewer_a1,
        "member_no_ws": member_no_ws,
        "org_b": org_b,
        "ws_b": ws_b,
        "admin_b": admin_b,
    }


def test_dataset_query_filters_search_sort_facets_groups_and_excludes_quick_tests():
    env = _setup_multi_tenant_env()
    org_a, ws_a1, user_a1 = env["org_a"], env["ws_a1"], env["admin_a1"]
    viewer_a1 = env["viewer_a1"]
    ws_a2, user_a2 = env["ws_a2"], env["admin_a2"]

    f_support = DatasetFolder.objects.create(
        organization=org_a, workspace=ws_a1, path="support"
    )
    f_billing = DatasetFolder.objects.create(
        organization=org_a, workspace=ws_a1, path="support/billing"
    )
    graph_a1 = Graph.no_workspace_objects.create(
        organization=org_a, workspace=ws_a1, name="Support Bot", created_by=user_a1
    )
    graph_a2 = Graph.no_workspace_objects.create(
        organization=org_a, workspace=ws_a2, name="Foreign WS Bot", created_by=user_a2
    )
    graph_deleted = Graph.no_workspace_objects.create(
        organization=org_a,
        workspace=ws_a1,
        name="Deleted Bot",
        created_by=user_a1,
        deleted=True,
    )

    ds_alpha = _make_dataset(
        org_a,
        ws_a1,
        user_a1,
        "Alpha Tickets",
        description="Refund escalation transcripts",
        tags=["billing", "p0"],
        metadata={"kind": "task_suite", "tier": 1, "active": True, "team": "core"},
        folder=f_billing,
        agent_ids=[graph_a1.id, graph_a2.id, graph_deleted.id],
    )
    ds_beta = _make_dataset(
        org_a,
        ws_a1,
        user_a1,
        "Beta Observe",
        source=DatasetSourceChoices.OBSERVE.value,
        tags=["eval"],
        metadata={"tier": 2, "active": False},
        folder=f_support,
    )
    ds_gamma = _make_dataset(
        org_a,
        ws_a1,
        user_a1,
        "Gamma Root",
        source=DatasetSourceChoices.DEMO.value,
    )
    # Must be excluded from dataset list query:
    _make_dataset(
        org_a,
        ws_a1,
        user_a1,
        "Snapshot Dataset",
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    _make_dataset(org_a, ws_a1, user_a1, "Deleted Dataset", deleted=True)
    # Foreign workspace dataset must not appear:
    _make_dataset(org_a, ws_a2, user_a2, "Other WS Dataset")

    # Columns & rows for ds_alpha, plus a deleted column that must not match search.
    col_live = Column.objects.create(
        dataset=ds_alpha,
        name="refund_reason",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    Column.objects.create(
        dataset=ds_alpha,
        name="secret_deleted_col",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        deleted=True,
    )
    Row.objects.create(dataset=ds_alpha, order=0)
    Row.objects.create(dataset=ds_alpha, order=1)
    Row.objects.create(dataset=ds_beta, order=0)

    # Real experiment + derived dataset vs quick test host (must be excluded from counts).
    real_exp = ExperimentsTable.objects.create(
        name="Real Exp",
        dataset=ds_alpha,
        experiment_type="llm",
        prompt_config=[],
        user=user_a1,
    )
    ExperimentDatasetTable.objects.create(name="Variant 1", experiment=real_exp)
    quick_exp = ExperimentsTable.objects.create(
        name="Quick test host",
        dataset=ds_alpha,
        experiment_type="llm",
        prompt_config=[],
        user=user_a1,
        run_metadata={"kind": "quick_test"},
    )
    ExperimentDatasetTable.objects.create(name="Quick variant", experiment=quick_exp)
    OptimizeDataset.no_workspace_objects.create(
        column=col_live,
        organization=org_a,
        workspace=ws_a1,
        name="Opt Alpha",
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version="v1",
    )

    # Viewer stars ds_gamma; admin does NOT star ds_gamma (stars are per-user).
    DatasetStar.objects.create(dataset=ds_beta, user=user_a1)
    DatasetStar.objects.create(dataset=ds_gamma, user=viewer_a1)

    client = _jwt_client(user_a1, org_a, ws_a1)

    resp = client.get("/model-hub/datasets/query/")
    assert resp.status_code == status.HTTP_200_OK, resp.json()
    DatasetQueryResponseSerializer(data=resp.json()).is_valid(raise_exception=True)

    result = resp.json()["result"]
    assert result["total_count"] == 3
    assert [d["name"] for d in result["datasets"]] == [
        "Beta Observe",  # starred by user_a1 leads when starred_first=True
        "Gamma Root",
        "Alpha Tickets",
    ]
    alpha_row = next(d for d in result["datasets"] if d["name"] == "Alpha Tickets")
    assert alpha_row["number_of_datapoints"] == 2
    assert alpha_row["number_of_experiments"] == 1
    assert alpha_row["derived_datasets"] == 1
    assert alpha_row["number_of_optimisations"] == 1
    assert alpha_row["folder"] == "support/billing"
    assert alpha_row["kind"] == "task_suite"
    # Cross-workspace & deleted graphs must be stripped from attachment_readback:
    assert alpha_row["agent_ids"] == [str(graph_a1.id)]
    assert alpha_row["agents"] == [{"id": str(graph_a1.id), "name": "Support Bot"}]
    assert result["metadata_types"] == {
        "active": "boolean",
        "kind": "categorical",
        "team": "categorical",
        "tier": "number",
    }
    assert result["folders"] == [
        {"path": "support", "count": 1, "total": 2},
        {"path": "support/billing", "count": 1, "total": 1},
    ]

    # Search by column name hits ds_alpha; deleted column name returns 0.
    col_search = client.get(
        "/model-hub/datasets/query/", {"search_text": "refund_reason"}
    )
    assert [d["id"] for d in col_search.json()["result"]["datasets"]] == [
        str(ds_alpha.id)
    ]
    del_search = client.get(
        "/model-hub/datasets/query/", {"search_text": "secret_deleted_col"}
    )
    assert del_search.json()["result"]["total_count"] == 0

    # starred_first=false + sort by number_of_datapoints desc.
    sorted_resp = client.get(
        "/model-hub/datasets/query/",
        {
            "starred_first": "false",
            "sort": json.dumps(
                [{"column_id": "number_of_datapoints", "type": "descending"}]
            ),
        },
    )
    assert sorted_resp.status_code == status.HTTP_200_OK
    assert [d["name"] for d in sorted_resp.json()["result"]["datasets"]][:2] == [
        "Alpha Tickets",
        "Beta Observe",
    ]

    # Subtree folder filter + numeric metadata filter (shows left_out for missing tier on ds_gamma).
    filtered = client.get(
        "/model-hub/datasets/query/",
        {
            "filters": json.dumps(
                [
                    {
                        "column_id": "folder",
                        "filter_config": {
                            "filter_op": "starts_with",
                            "filter_value": "support",
                        },
                    },
                    {
                        "column_id": "metadata.tier",
                        "filter_config": {
                            "filter_op": "between",
                            "filter_value": [1, 1],
                        },
                    },
                ]
            )
        },
    )
    assert filtered.status_code == status.HTTP_200_OK
    assert [d["id"] for d in filtered.json()["result"]["datasets"]] == [
        str(ds_alpha.id)
    ]

    # Numeric filter on metadata.tier reports ds_gamma in left_out["metadata.tier"].
    left_out_resp = client.get(
        "/model-hub/datasets/query/",
        {
            "filters": json.dumps(
                [
                    {
                        "column_id": "metadata.tier",
                        "filter_config": {
                            "filter_op": "greater_than_or_equal",
                            "filter_value": 1,
                        },
                    }
                ]
            )
        },
    )
    assert left_out_resp.status_code == status.HTTP_200_OK
    assert left_out_resp.json()["result"]["left_out"] == {"metadata.tier": 1}

    # Group by folder returns 3 groups including "No folder".
    grouped = client.get("/model-hub/datasets/query/", {"group_by": "folder"})
    assert grouped.status_code == status.HTTP_200_OK
    DatasetQueryResponseSerializer(data=grouped.json()).is_valid(raise_exception=True)
    assert [g["label"] for g in grouped.json()["result"]["groups"]] == [
        "support",
        "support/billing",
        "No folder",
    ]

    # Columns flag turned off omits created_by / created_by_name / source / updated_at.
    with override_settings(DATASET_LIST_COLUMNS_ENABLED=False):
        hidden_cols = client.get("/model-hub/datasets/query/")
        assert hidden_cols.status_code == status.HTTP_200_OK
        DatasetQueryResponseSerializer(data=hidden_cols.json()).is_valid(
            raise_exception=True
        )
        assert "source" not in hidden_cols.json()["result"]["datasets"][0]


def test_dataset_query_validation_errors():
    env = _setup_multi_tenant_env()
    client = _jwt_client(env["admin_a1"], env["org_a"], env["ws_a1"])

    bad_cases = [
        {"unexpected_param": "1"},
        {"page": "-1"},
        {"page_size": "101"},
        {"filters": "{bad-json"},
        {
            "filters": json.dumps(
                [
                    {
                        "column_id": "nonexistent",
                        "filter_config": {"filter_op": "equals", "filter_value": "x"},
                    }
                ]
            )
        },
        {
            "filters": json.dumps(
                [
                    {
                        "column_id": "last_pass",
                        "filter_config": {"filter_op": "equals", "filter_value": 1},
                    }
                ]
            )
        },
        {"group_by": "name"},
    ]
    for params in bad_cases:
        resp = client.get("/model-hub/datasets/query/", params)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, (params, resp.json())
        assert resp.json()["status"] is False


def test_dataset_folders_crud_relocate_delete_and_move_datasets():
    env = _setup_multi_tenant_env()
    org_a, ws_a1, user_a1 = env["org_a"], env["ws_a1"], env["admin_a1"]
    client = _jwt_client(user_a1, org_a, ws_a1)

    # Create nested path creates ancestors atomically.
    create_resp = client.post(
        "/model-hub/dataset-folders/",
        {"path": "support/billing/refunds"},
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.json()
    FolderResponseSerializer(data=create_resp.json()).is_valid(raise_exception=True)
    refunds_id = create_resp.json()["result"]["id"]

    inv_resp = client.get("/model-hub/dataset-folders/")
    assert inv_resp.status_code == status.HTTP_200_OK
    FolderListResponseSerializer(data=inv_resp.json()).is_valid(raise_exception=True)
    paths = [f["path"] for f in inv_resp.json()["result"]["folders"]]
    assert paths == ["support", "support/billing", "support/billing/refunds"]

    # Duplicate path & invalid path rejected with 400.
    dup_resp = client.post(
        "/model-hub/dataset-folders/", {"path": "support/billing"}, format="json"
    )
    assert dup_resp.status_code == status.HTTP_400_BAD_REQUEST
    bad_path = client.post(
        "/model-hub/dataset-folders/", {"path": "support/../etc"}, format="json"
    )
    assert bad_path.status_code == status.HTTP_400_BAD_REQUEST

    # Move datasets into nested folder and unfile back to null.
    ds1 = _make_dataset(org_a, ws_a1, user_a1, "Move One")
    ds2 = _make_dataset(org_a, ws_a1, user_a1, "Move Two")
    DatasetStar.objects.create(dataset=ds1, user=user_a1)

    move_resp = client.post(
        "/model-hub/dataset-folders/move-datasets/",
        {"dataset_ids": [str(ds1.id), str(ds2.id)], "folder_id": refunds_id},
        format="json",
    )
    assert move_resp.status_code == status.HTTP_200_OK, move_resp.json()
    FolderMoveResponseSerializer(data=move_resp.json()).is_valid(raise_exception=True)

    # Check folder inventory counts + filter_dataset_folders helper.
    inv_after = client.get("/model-hub/dataset-folders/").json()["result"]
    assert inv_after["all_count"] == 2
    assert inv_after["no_folder_count"] == 0
    assert inv_after["starred_count"] == 1
    by_path = {f["path"]: f for f in inv_after["folders"]}
    assert by_path["support"]["total"] == 2
    assert by_path["support"]["count"] == 0
    assert by_path["support/billing/refunds"]["count"] == 2

    support_id = by_path["support"]["id"]
    detail_resp = client.get(f"/model-hub/dataset-folders/{support_id}/")
    assert detail_resp.status_code == status.HTTP_200_OK
    FolderResponseSerializer(data=detail_resp.json()).is_valid(raise_exception=True)
    assert detail_resp.json()["result"]["total"] == 2

    assert (
        filter_dataset_folders(
            Dataset.objects.filter(workspace=ws_a1), {"folder_path": "support"}
        ).count()
        == 2
    )
    assert (
        filter_dataset_folders(
            Dataset.objects.filter(workspace=ws_a1), {"folder_path": ""}
        ).count()
        == 0
    )

    # Relocating folder inside itself fails with 400.
    self_move = client.patch(
        f"/model-hub/dataset-folders/{support_id}/",
        {"path": "support/sub"},
        format="json",
    )
    assert self_move.status_code == status.HTTP_400_BAD_REQUEST

    # Relocating support -> ops/cx relocates subtree & creates ops ancestor.
    relocate = client.patch(
        f"/model-hub/dataset-folders/{support_id}/",
        {"path": "ops/cx"},
        format="json",
    )
    assert relocate.status_code == status.HTTP_200_OK, relocate.json()
    FolderResponseSerializer(data=relocate.json()).is_valid(raise_exception=True)
    after_relocate = [
        f["path"]
        for f in client.get("/model-hub/dataset-folders/").json()["result"]["folders"]
    ]
    assert after_relocate == [
        "ops",
        "ops/cx",
        "ops/cx/billing",
        "ops/cx/billing/refunds",
    ]

    # Deleting subtree keeps datasets (sets folder to None).
    del_resp = client.delete(f"/model-hub/dataset-folders/{support_id}/")
    assert del_resp.status_code == status.HTTP_200_OK, del_resp.json()
    DevelopDatasetMessageResponseSerializer(data=del_resp.json()).is_valid(
        raise_exception=True
    )
    ds1.refresh_from_db()
    ds2.refresh_from_db()
    assert ds1.folder_id is None
    assert ds2.folder_id is None
    assert [
        f["path"]
        for f in client.get("/model-hub/dataset-folders/").json()["result"]["folders"]
    ] == ["ops"]

    # Moving to folder_id=None succeeds cleanly.
    ds1.folder = DatasetFolder.objects.get(
        organization=org_a, workspace=ws_a1, path="ops"
    )
    ds1.save(update_fields=["folder"])
    unfile_resp = client.post(
        "/model-hub/dataset-folders/move-datasets/",
        {"dataset_ids": [str(ds1.id)], "folder_id": None},
        format="json",
    )
    assert unfile_resp.status_code == status.HTTP_200_OK
    ds1.refresh_from_db()
    assert ds1.folder_id is None


def test_dataset_stars_idempotency_flag_and_viewer_access():
    env = _setup_multi_tenant_env()
    org_a, ws_a1, admin_a1 = env["org_a"], env["ws_a1"], env["admin_a1"]
    viewer_a1 = env["viewer_a1"]
    ds = _make_dataset(org_a, ws_a1, admin_a1, "Star Target")

    viewer_client = _jwt_client(viewer_a1, org_a, ws_a1)
    # Viewer can star and unstar a visible dataset (workspace_write_exempt = True).
    post1 = viewer_client.post(f"/model-hub/datasets/{ds.id}/star/", {}, format="json")
    assert post1.status_code == status.HTTP_200_OK, post1.json()
    DatasetStarResponseSerializer(data=post1.json()).is_valid(raise_exception=True)
    assert post1.json()["result"] == {"dataset_id": str(ds.id), "starred": True}

    post2 = viewer_client.post(f"/model-hub/datasets/{ds.id}/star/", {}, format="json")
    assert post2.status_code == status.HTTP_200_OK
    assert DatasetStar.objects.filter(dataset=ds, user=viewer_a1).count() == 1

    # Admin's query view must NOT see viewer's personal star.
    admin_client = _jwt_client(admin_a1, org_a, ws_a1)
    admin_list = admin_client.get("/model-hub/datasets/query/").json()["result"]
    assert admin_list["datasets"][0]["starred"] is False

    del_resp = viewer_client.delete(f"/model-hub/datasets/{ds.id}/star/")
    assert del_resp.status_code == status.HTTP_200_OK
    DatasetStarResponseSerializer(data=del_resp.json()).is_valid(raise_exception=True)
    assert del_resp.json()["result"] == {"dataset_id": str(ds.id), "starred": False}
    assert DatasetStar.objects.filter(dataset=ds, user=viewer_a1).count() == 0

    with override_settings(DSX_DATASET_STARS_ENABLED=False):
        disabled = viewer_client.post(
            f"/model-hub/datasets/{ds.id}/star/", {}, format="json"
        )
        assert disabled.status_code == status.HTTP_404_NOT_FOUND


def test_strict_workspace_tenancy_and_viewer_write_denial():
    env = _setup_multi_tenant_env()
    org_a, ws_a1, ws_a2 = env["org_a"], env["ws_a1"], env["ws_a2"]
    org_b, ws_b = env["org_b"], env["ws_b"]
    admin_a1, admin_a2 = env["admin_a1"], env["admin_a2"]
    viewer_a1 = env["viewer_a1"]
    admin_b = env["admin_b"]
    member_no_ws = env["member_no_ws"]

    folder_a1 = DatasetFolder.objects.create(
        organization=org_a, workspace=ws_a1, path="a1-only"
    )
    folder_a2 = DatasetFolder.objects.create(
        organization=org_a, workspace=ws_a2, path="a2-only"
    )
    ds_a1 = _make_dataset(org_a, ws_a1, admin_a1, "WS A1 DS", folder=folder_a1)
    ds_a2 = _make_dataset(org_a, ws_a2, admin_a2, "WS A2 DS", folder=folder_a2)
    ds_b = _make_dataset(org_b, ws_b, admin_b, "Org B DS")

    client_a2 = _jwt_client(admin_a2, org_a, ws_a2)
    client_b = _jwt_client(admin_b, org_b, ws_b)
    viewer_client = _jwt_client(viewer_a1, org_a, ws_a1)
    unauth = APIClient()

    # 1. Unauthenticated callers refused across all endpoints.
    for method, url in [
        ("get", "/model-hub/datasets/query/"),
        ("get", "/model-hub/dataset-folders/"),
        ("post", "/model-hub/dataset-folders/"),
        ("get", f"/model-hub/dataset-folders/{folder_a1.id}/"),
        ("post", "/model-hub/dataset-folders/move-datasets/"),
        ("post", f"/model-hub/datasets/{ds_a1.id}/star/"),
    ]:
        resp = getattr(unauth, method)(url)
        assert resp.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    # 2. Same-org different-workspace isolation (WS A2 cannot touch WS A1 folders/datasets).
    q_a2 = client_a2.get("/model-hub/datasets/query/").json()["result"]
    assert [d["id"] for d in q_a2["datasets"]] == [str(ds_a2.id)]
    assert [f["path"] for f in q_a2["folders"]] == ["a2-only"]

    assert (
        client_a2.get(f"/model-hub/dataset-folders/{folder_a1.id}/").status_code == 404
    )
    assert (
        client_a2.patch(
            f"/model-hub/dataset-folders/{folder_a1.id}/",
            {"path": "hijacked"},
            format="json",
        ).status_code
        == 404
    )
    assert (
        client_a2.delete(f"/model-hub/dataset-folders/{folder_a1.id}/").status_code
        == 404
    )
    assert (
        client_a2.post(
            f"/model-hub/datasets/{ds_a1.id}/star/", {}, format="json"
        ).status_code
        == 404
    )

    # Mixed-tenant batch move from WS A2 referencing ds_a2 + ds_a1 fails whole and leaves ds_a2 untouched.
    mixed_move = client_a2.post(
        "/model-hub/dataset-folders/move-datasets/",
        {"dataset_ids": [str(ds_a2.id), str(ds_a1.id)], "folder_id": None},
        format="json",
    )
    assert mixed_move.status_code == status.HTTP_404_NOT_FOUND
    ds_a2.refresh_from_db()
    assert ds_a2.folder_id == folder_a2.id

    # Cross-workspace folder move target rejected.
    cross_folder_move = client_a2.post(
        "/model-hub/dataset-folders/move-datasets/",
        {"dataset_ids": [str(ds_a2.id)], "folder_id": str(folder_a1.id)},
        format="json",
    )
    assert cross_folder_move.status_code == status.HTTP_404_NOT_FOUND

    # 3. Cross-organization isolation (Org B cannot see or mutate Org A).
    assert (
        client_b.get(f"/model-hub/dataset-folders/{folder_a1.id}/").status_code == 404
    )
    assert (
        client_b.post(
            f"/model-hub/datasets/{ds_a1.id}/star/", {}, format="json"
        ).status_code
        == 404
    )
    assert [
        d["id"]
        for d in client_b.get("/model-hub/datasets/query/").json()["result"]["datasets"]
    ] == [str(ds_b.id)]

    # 4. Member with zero workspace memberships is refused cleanly by auth.
    member_nows_client = _jwt_client(member_no_ws, org_a, None)
    for url in [
        "/model-hub/datasets/query/",
        "/model-hub/dataset-folders/",
    ]:
        assert member_nows_client.get(url).status_code == status.HTTP_403_FORBIDDEN

    # 5. Viewer RBAC: allowed on reads & star, denied on folder mutations.
    assert viewer_client.get("/model-hub/datasets/query/").status_code == 200
    assert viewer_client.get("/model-hub/dataset-folders/").status_code == 200
    assert (
        viewer_client.post(
            "/model-hub/dataset-folders/", {"path": "viewer-cant"}, format="json"
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        viewer_client.patch(
            f"/model-hub/dataset-folders/{folder_a1.id}/",
            {"path": "viewer-cant"},
            format="json",
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        viewer_client.delete(f"/model-hub/dataset-folders/{folder_a1.id}/").status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        viewer_client.post(
            "/model-hub/dataset-folders/move-datasets/",
            {"dataset_ids": [str(ds_a1.id)], "folder_id": None},
            format="json",
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )


def test_dataset_query_pagination_group_facets_and_folder_conflicts():
    env = _setup_multi_tenant_env()
    org_a, ws_a1, admin_a1 = env["org_a"], env["ws_a1"], env["admin_a1"]
    client = _jwt_client(admin_a1, org_a, ws_a1)

    client.post("/model-hub/dataset-folders/", {"path": "existing"}, format="json")
    conflict_src = client.post(
        "/model-hub/dataset-folders/", {"path": "moving"}, format="json"
    ).json()["result"]["id"]

    # Relocating onto an already-existing folder fails with 400.
    patch_conflict = client.patch(
        f"/model-hub/dataset-folders/{conflict_src}/",
        {"path": "existing"},
        format="json",
    )
    assert patch_conflict.status_code == status.HTTP_400_BAD_REQUEST

    # Unexpected field on folder delete or star POST fails with 400.
    assert (
        client.delete(
            f"/model-hub/dataset-folders/{conflict_src}/",
            {"unexpected": True},
            format="json",
        ).status_code
        == status.HTTP_400_BAD_REQUEST
    )

    f_existing = DatasetFolder.objects.get(
        organization=org_a, workspace=ws_a1, path="existing"
    )
    d1 = _make_dataset(
        org_a, ws_a1, admin_a1, "Page 1", tags=["t1", "t2"], folder=f_existing
    )
    _make_dataset(org_a, ws_a1, admin_a1, "Page 2", tags=["t1"])
    _make_dataset(org_a, ws_a1, admin_a1, "Page 3")
    assert (
        client.post(
            f"/model-hub/datasets/{d1.id}/star/", {"extra": 1}, format="json"
        ).status_code
        == status.HTTP_400_BAD_REQUEST
    )

    page0 = client.get(
        "/model-hub/datasets/query/",
        {
            "page": 0,
            "page_size": 2,
            "sort": json.dumps([{"column_id": "name", "type": "ascending"}]),
            "starred_first": "false",
        },
    ).json()["result"]
    assert page0["total_count"] == 3
    assert page0["total_pages"] == 2
    assert [d["name"] for d in page0["datasets"]] == ["Page 1", "Page 2"]

    page1 = client.get(
        "/model-hub/datasets/query/",
        {
            "page": 1,
            "page_size": 2,
            "sort": json.dumps([{"column_id": "name", "type": "ascending"}]),
            "starred_first": "false",
        },
    ).json()["result"]
    assert [d["name"] for d in page1["datasets"]] == ["Page 3"]

    by_tag = client.get("/model-hub/datasets/query/", {"group_by": "tag"}).json()[
        "result"
    ]
    tag_labels = {g["label"]: g["count"] for g in by_tag["groups"]}
    assert tag_labels == {"t1": 2, "t2": 1, "No tag": 1}

    no_folder = client.get(
        "/model-hub/datasets/query/",
        {
            "filters": json.dumps(
                [{"column_id": "folder", "filter_config": {"filter_op": "is_null"}}]
            )
        },
    ).json()["result"]
    assert sorted(d["name"] for d in no_folder["datasets"]) == ["Page 2", "Page 3"]
