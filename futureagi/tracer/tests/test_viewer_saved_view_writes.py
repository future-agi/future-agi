"""What the server refuses a workspace Viewer around saved views.

The web pages switch these controls off for a Viewer (close and rename of a
view's tab, Save View and the Imagine button of the trace, voice and chat
windows), a view the Viewer made before included. The viewer signs in for
real, so the write check of the sign-in runs as it does in the app.
"""

import pytest
from django.apps import apps

from accounts.tests.test_rbac_regressions import (
    _jwt_client,
    _make_workspace_user,
    _member_client,
    _viewer_client,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.saved_view import SavedView

pytestmark = pytest.mark.django_db

WRITE_REFUSED = "Write access denied to this workspace"


@pytest.fixture
def viewer(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="saved-view-viewer",
    )


def _view(user, workspace, project, **fields):
    return SavedView.no_workspace_objects.create(
        project=project,
        workspace=workspace,
        created_by=user,
        name="Slow calls",
        tab_type="traces",
        visibility="personal",
        config={},
        **fields,
    )


def _refused(response):
    assert response.status_code == 403, response.content
    assert WRITE_REFUSED in str(response.data)


def test_viewer_reads_but_cannot_change_their_own_view(
    organization, workspace, observe_project, viewer
):
    view = _view(viewer, workspace, observe_project)
    client = _jwt_client(viewer, organization, workspace)
    path = f"/tracer/saved-views/{view.id}/"

    listed = client.get("/tracer/saved-views/", {"project_id": observe_project.id})
    assert listed.status_code == 200, listed.content
    assert [row["id"] for row in listed.json()["result"]["custom_views"]] == [
        str(view.id)
    ]

    _refused(client.patch(path, {"name": "Renamed"}, format="json"))
    _refused(client.delete(path))
    _refused(client.post(f"{path}duplicate/", {}, format="json"))
    _refused(
        client.post(
            "/tracer/saved-views/reorder/",
            {
                "project_id": str(observe_project.id),
                "order": [{"id": str(view.id), "position": 3}],
            },
            format="json",
        )
    )

    view.refresh_from_db()
    assert (view.name, view.deleted) == ("Slow calls", False)


@pytest.mark.skipif(
    not apps.is_installed("ee.falcon_ai"), reason="Falcon AI is not installed"
)
def test_a_viewer_may_chat_about_an_imagine_view_and_not_save_it(
    organization, workspace, observe_project
):
    body = {"title": "Chart the latency", "context_page": "imagine"}
    for client in (_viewer_client, _member_client):
        # The plan has the next word. What Falcon may do for a Viewer: read_only_role.py.
        answer = client(organization, workspace).post(
            "/falcon-ai/conversations/", body, format="json"
        )
        assert answer.status_code in (201, 402), answer.content

    view = {"project_id": str(observe_project.id), "name": "Latency"}
    view |= {"tab_type": "imagine", "config": {}}
    _refused(
        _viewer_client(organization, workspace).post(
            "/tracer/saved-views/", view, format="json"
        )
    )
