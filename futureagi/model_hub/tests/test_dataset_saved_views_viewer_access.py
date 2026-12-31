"""A workspace Viewer keeps private dataset views and never changes shared ones.

Signs in with a real token: the workspace write check runs in authentication,
which ``force_authenticate`` skips.
"""

from types import SimpleNamespace

import pytest
from rest_framework import status

from model_hub.models.dataset_views import DatasetSavedView
from model_hub.serializers.dataset_views import (
    DatasetViewDeletedResponseSerializer,
    DatasetViewListResponseSerializer,
    DatasetViewResponseSerializer,
)
from model_hub.tests.test_datasets_list_query_folders_stars import (
    _create_user_with_membership,
    _jwt_client,
    _make_dataset,
    _setup_multi_tenant_env,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

VIEWS_URL = "/model-hub/r3/saved-views/"
STATE = {"density": "compact", "q": "refund"}


@pytest.fixture(params=["organization_viewer", "organization_member"])
def scope(request, db):
    """One dataset and a signed-in Viewer of its workspace."""
    env = _setup_multi_tenant_env()
    org, workspace, admin = env["org_a"], env["ws_a1"], env["admin_a1"]
    viewer = env["viewer_a1"]
    if request.param == "organization_member":
        # An organization Member can hold a Viewer seat in one workspace.
        viewer = _create_user_with_membership(
            org,
            workspace,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_VIEWER,
            ws_level=Level.WORKSPACE_VIEWER,
            prefix="member-with-viewer-seat",
        )
    return SimpleNamespace(
        org=org,
        workspace=workspace,
        admin=admin,
        viewer=viewer,
        dataset=_make_dataset(org, workspace, admin, "Viewed dataset"),
        client=_jwt_client(viewer, org, workspace),
    )


def _create(scope, *, shared, client=None):
    return (client or scope.client).post(
        VIEWS_URL,
        {
            "surface": "grid",
            "scope": str(scope.dataset.id),
            "name": "Refund rows",
            "state": STATE,
            "shared": shared,
        },
        format="json",
    )


def _restore(scope, view_id):
    return scope.client.post(
        VIEWS_URL,
        {
            "surface": "grid",
            "scope": str(scope.dataset.id),
            "restore_id": str(view_id),
        },
        format="json",
    )


def _stored_view(scope, *, author, shared):
    return DatasetSavedView.objects.create(
        dataset=scope.dataset,
        created_by=author,
        name="Stored view",
        state=STATE,
        shared=shared,
    )


def test_viewer_saves_deletes_and_restores_their_own_private_view(scope):
    saved = _create(scope, shared=False)
    assert saved.status_code == status.HTTP_200_OK, saved.json()
    DatasetViewResponseSerializer(data=saved.json()).is_valid(raise_exception=True)
    result = saved.json()["result"]
    assert result["name"] == "Refund rows"
    assert result["shared"] is False
    assert result["mine"] is True
    assert result["can_delete"] is True
    view = DatasetSavedView.objects.get(id=result["id"])
    assert view.created_by_id == scope.viewer.id

    deleted = scope.client.delete(f"{VIEWS_URL}{view.id}/")
    assert deleted.status_code == status.HTTP_200_OK, deleted.json()
    DatasetViewDeletedResponseSerializer(data=deleted.json()).is_valid(
        raise_exception=True
    )
    assert deleted.json()["result"] == {"id": str(view.id)}
    view.refresh_from_db()
    assert view.deleted is True

    restored = _restore(scope, view.id)
    assert restored.status_code == status.HTTP_200_OK, restored.json()
    assert restored.json()["result"]["id"] == str(view.id)
    view.refresh_from_db()
    assert view.deleted is False


def test_viewer_cannot_save_a_shared_view(scope):
    refused = _create(scope, shared=True)
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    assert not DatasetSavedView.objects.filter(dataset=scope.dataset).exists()


# A Member who shared a view and was later made a Viewer is still its author.
@pytest.mark.parametrize("author", ["admin", "viewer"])
def test_viewer_cannot_delete_or_restore_a_shared_view(scope, author):
    view = _stored_view(scope, author=getattr(scope, author), shared=True)

    listed = scope.client.get(
        VIEWS_URL, {"surface": "grid", "scope": str(scope.dataset.id)}
    )
    assert listed.status_code == status.HTTP_200_OK, listed.json()
    DatasetViewListResponseSerializer(data=listed.json()).is_valid(raise_exception=True)
    (row,) = listed.json()["result"]["results"]
    assert row["id"] == str(view.id)
    assert row["can_delete"] is False

    refused = scope.client.delete(f"{VIEWS_URL}{view.id}/")
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    view.refresh_from_db()
    assert view.deleted is False

    view.deleted = True
    view.save(update_fields=["deleted"])
    refused = _restore(scope, view.id)
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    view.refresh_from_db()
    assert view.deleted is True


def test_viewer_cannot_reach_another_users_private_view(scope):
    view = _stored_view(scope, author=scope.admin, shared=False)

    refused = scope.client.delete(f"{VIEWS_URL}{view.id}/")
    assert refused.status_code == status.HTTP_404_NOT_FOUND, refused.json()

    view.deleted = True
    view.save(update_fields=["deleted"])
    refused = _restore(scope, view.id)
    assert refused.status_code == status.HTTP_404_NOT_FOUND, refused.json()
    view.refresh_from_db()
    assert view.deleted is True


def test_workspace_admin_still_shares_and_deletes_a_view_someone_shared(scope):
    view = _stored_view(scope, author=scope.viewer, shared=True)
    admin_client = _jwt_client(scope.admin, scope.org, scope.workspace)

    shared = _create(scope, shared=True, client=admin_client)
    assert shared.status_code == status.HTTP_200_OK, shared.json()
    assert shared.json()["result"]["shared"] is True

    deleted = admin_client.delete(f"{VIEWS_URL}{view.id}/")
    assert deleted.status_code == status.HTTP_200_OK, deleted.json()
    view.refresh_from_db()
    assert view.deleted is True
